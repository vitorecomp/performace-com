"""Tests for preflight, Terraform wrapper, placement failover, supervision, and GcpProvider."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from helpers.common.bus import FileBus
from helpers.common.errors import BenchError
from helpers.common.proc import CmdResult
from helpers.runner.gcp.client import GcloudClient
from helpers.runner.gcp.placement import classify_terraform_error, provision_with_failover
from helpers.runner.gcp.preflight import run_preflight
from helpers.runner.gcp.provider import BOOT_AND_BUILD_ALLOWANCE_S, GcpProvider
from helpers.runner.gcp.terraform import TerraformError, TerraformRunner
from helpers.runner.provider import (
    DestroyRequest,
    PreflightRequest,
    ProvisionRequest,
    SuperviseRequest,
)
from tests.gcp.fakes import FakeCloudClient

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_ID = "20261204-031500-abc1234"


def _sample_job(topology: str = "vm-pair") -> dict[str, Any]:
    hosts: dict[str, Any] = {
        "sut": {"machine_type": "c4-standard-4"},
        "loadgen": {"machine_type": "c4-standard-16"},
    }
    deps: list[dict[str, Any]] = []
    if topology == "vm-tier":
        hosts["dependency"] = {"machine_type": "c4-standard-4"}
        deps = [{"name": "pg", "image": "postgres@sha256:" + "a" * 64, "port": 5432}]
    return {
        "schema_version": 1,
        "run_id": RUN_ID,
        "provider": "gcp",
        "profile": "full",
        "benchmark": {"slug": "rust-vs-zig-http"},
        "topology": {"kind": topology, "arch": "amd64", "hosts": hosts},
        "sut": {"execution": "container", "port": 8080},
        "dependencies": deps,
        "scenarios": [
            {
                "name": "plaintext",
                "idle_sample_s": 5,
                "warmup": {"clients": 100, "duration_s": 15},
                "stages": [{"clients": 500, "duration_s": 15}],
                "cooldown_s": 20,
            }
        ],
        "units": [{"unit_id": "t1-plaintext-rust-actix", "trial": 1, "scenario": "plaintext", "candidate": "rust-actix"}],
        "network": {"mode": "host", "ports": {"sut": 8080, "node_exporter": 9100, "cgroup_exporter": 9101}},
        "limits": {"unit_timeout_s": 420, "run_timeout_s": 5400},
    }


def _fake_tf_outputs(zone: str, epoch: int, bucket: str) -> dict[str, Any]:
    return {
        "bucket_name": {"value": bucket},
        "bus_url": {"value": f"gs://{bucket}/runs/{RUN_ID}"},
        "service_account_email": {"value": f"pb-{RUN_ID}@demo-proj.iam.gserviceaccount.com"},
        "network_name": {"value": f"perfbench-{RUN_ID}-vpc"},
        "subnet_name": {"value": f"perfbench-{RUN_ID}-subnet"},
        "router_name": {"value": f"perfbench-{RUN_ID}-router"},
        "nat_name": {"value": f"perfbench-{RUN_ID}-nat"},
        "region": {"value": "us-central1"},
        "zone": {"value": zone},
        "epoch": {"value": epoch},
        "instances": {
            "value": {
                "sut": {
                    "name": f"perfbench-{RUN_ID}-e{epoch}-sut",
                    "instance_id": f"1000{epoch}",
                    "zone": zone,
                    "machine_type": "c4-standard-4",
                    "internal_ip": "10.42.0.2",
                    "provisioning": "spot",
                },
                "loadgen": {
                    "name": f"perfbench-{RUN_ID}-e{epoch}-loadgen",
                    "instance_id": f"2000{epoch}",
                    "zone": zone,
                    "machine_type": "c4-standard-16",
                    "internal_ip": "10.42.0.3",
                    "provisioning": "spot",
                },
            }
        },
    }


class _FakeClock:
    def __init__(self, start_mono: float = 1000.0, start_wall: float = 1_764_818_100.0) -> None:
        self.mono = start_mono
        self.wall = start_wall

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return self.wall

    def sleep(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += seconds


# --- Preflight tests ---


def test_preflight_allows_zero_preemptible_cpus_and_creates_nothing(tmp_path: Path) -> None:
    client = FakeCloudClient()
    # Explicitly verify contract 14.5: PREEMPTIBLE_CPUS=0 with CPUS=200 must pass!
    client.quotas["us-central1"]["PREEMPTIBLE_CPUS"] = {"limit": 0.0, "usage": 0.0}
    client.quotas["us-central1"]["CPUS"] = {"limit": 200.0, "usage": 4.0}
    client.machine_zones[("us-central1", "c4-standard-4")] = ["us-central1-a", "us-central1-b"]
    client.machine_zones[("us-central1", "c4-standard-16")] = ["us-central1-b", "us-central1-c"]

    provider = GcpProvider(client=client)
    res = provider.preflight(
        PreflightRequest(
            repo_root=REPO_ROOT,
            run_id=RUN_ID,
            job=_sample_job(),
            work_dir=tmp_path / "run",
            project="demo-proj",
            region="us-central1",
            provisioning="spot",
        )
    )
    assert res.ok is True
    assert res.zones == ("us-central1-b",)
    assert res.sut_usd_per_hour["on_demand"] is not None
    assert res.sut_usd_per_hour["spot"] is not None
    assert res.estimated_cost_usd is not None and res.estimated_cost_usd > 0
    assert res.notes["boot_and_build_allowance_s"] == BOOT_AND_BUILD_ALLOWANCE_S == 300.0
    assert any("PREEMPTIBLE_CPUS" in w for w in res.warnings)
    assert client.adc_probe_calls == [("demo-proj", "us-central1")]
    # Nothing created during preflight (before user confirmation)
    assert client.mutating_calls == []
    assert not (tmp_path / "run" / "tf").exists()


def test_preflight_fails_on_missing_api_low_cpus_or_no_common_zone() -> None:
    # Missing API
    client = FakeCloudClient(enabled_services={"compute.googleapis.com"})
    with pytest.raises(BenchError, match="storage.googleapis.com") as exc_info:
        run_preflight(
            client,
            project_id="demo-proj",
            region="us-central1",
            host_machine_types={"sut": "c4-standard-4", "loadgen": "c4-standard-16"},
        )
    assert "gcloud services enable" in (exc_info.value.hint or "")

    # Low CPUS quota
    client2 = FakeCloudClient()
    client2.quotas["us-central1"]["CPUS"] = {"limit": 16.0, "usage": 0.0}
    with pytest.raises(BenchError, match="Insufficient regional CPUS quota"):
        run_preflight(
            client2,
            project_id="demo-proj",
            region="us-central1",
            host_machine_types={"sut": "c4-standard-4", "loadgen": "c4-standard-16"},
        )

    # Disjoint machine-type zones
    client3 = FakeCloudClient()
    client3.machine_zones[("us-central1", "c4-standard-4")] = ["us-central1-a"]
    client3.machine_zones[("us-central1", "c4-standard-16")] = ["us-central1-f"]
    with pytest.raises(BenchError, match="No zone in us-central1 offers all required machine types"):
        run_preflight(
            client3,
            project_id="demo-proj",
            region="us-central1",
            host_machine_types={"sut": "c4-standard-4", "loadgen": "c4-standard-16"},
        )


# --- Error classification & placement tests ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Error 503: ZONE_RESOURCE_POOL_EXHAUSTED in us-central1-a", "capacity"),
        (
            "googleapi: Error 400: The zone 'projects/demo/zones/us-central1-a' does not have enough resources available to fulfill the request. Try a different zone, or try again later., ZONE_RESOURCE_POOL_EXHAUSTED",
            "capacity",
        ),
        ("The zone 'us-central1-b' does not have enough resources available to fulfill the request.", "capacity"),
        ("STOCKOUT: temporary Spot capacity unavailable", "capacity"),
        ("googleapi: Error 404: Service account pb-20261204-031500-abc1234@demo.iam.gserviceaccount.com does not exist.", "transient"),
        ("googleapi: Error 400: The service account pb-20261204-031500-abc1234@... was not found", "transient"),
        ("googleapi: Error 503: Backend Error", "transient"),
        ("Error 403: PERMISSION_DENIED: Required 'compute.instances.create' permission", "fatal"),
        ("Error 403: QUOTA_EXCEEDED: Quota 'CPUS' exceeded. Limit: 24.0 in region us-central1.", "fatal"),
        ("QUOTA_EXCEEDED and RESOURCE_EXHAUSTED in us-central1", "fatal"),
        ("Error 412: Constraint constraints/compute.requireOsLogin violated", "fatal"),
        ("Error 400: INVALID_ARGUMENT: Invalid value for field 'machineType'", "fatal"),
        ("googleapi: Error 400: Bad Request, invalid", "fatal"),
        ("Some unexpected syntax error in tf config", "fatal"),
    ],
)
def test_classify_terraform_error(text: str, expected: str) -> None:
    assert classify_terraform_error(text) == expected


def test_placement_cycles_zones_on_capacity_and_stops_at_once_on_fatal(tmp_path: Path) -> None:
    client = FakeCloudClient()
    calls: list[tuple[str, str, str | None]] = []
    outcomes = [
        (1, "", "Error: ZONE_RESOURCE_POOL_EXHAUSTED in us-central1-a"),
        (1, "", "Error: STOCKOUT in us-central1-b"),
        (0, "Apply complete! Resources: 10 added.", ""),
    ]
    apply_idx = 0

    def fake_run(cmd, *, env=None, **_kwargs):
        nonlocal apply_idx
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="Initialized", stderr="", duration_s=0.01)
        if sub == "apply":
            vars_data = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            calls.append((sub, vars_data["zone"], (env or {}).get("GOOGLE_OAUTH_ACCESS_TOKEN")))
            rc, out, err = outcomes[apply_idx]
            apply_idx += 1
            if rc == 0:
                (chdir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "vm"}]}))
            return CmdResult(args=tuple(cmd), returncode=rc, stdout=out, stderr=err, duration_s=0.01)
        if sub == "output":
            vars_data = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            return CmdResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps(_fake_tf_outputs(vars_data["zone"], vars_data["epoch"], vars_data["bucket_name"])),
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(f"unexpected cmd {cmd}")

    emitted: list[str] = []
    tf = TerraformRunner(run_fn=fake_run, emit=emitted.append)
    staged = tf.stage_workspace(REPO_ROOT, "vm-pair", tmp_path / "tf")
    clock = _FakeClock()

    res = provision_with_failover(
        tf,
        staged,
        base_vars={"project_id": "demo-proj", "region": "us-central1", "bucket_name": f"perfbench-{RUN_ID}-12345678", "provisioning": "spot"},
        zones=("us-central1-a", "us-central1-b"),
        epoch=1,
        log_dir=tmp_path / "logs",
        backoff_s=5.0,
        sleep_fn=clock.sleep,
        clock_fn=clock.monotonic,
        emit=emitted.append,
    )
    assert res.zone == "us-central1-a"  # succeeded on round 2!
    assert res.attempts == 3
    assert [c[1] for c in calls] == ["us-central1-a", "us-central1-b", "us-central1-a"]
    # Terraform must NEVER inject GOOGLE_OAUTH_ACCESS_TOKEN (uses provider ADC discovery)
    assert [c[2] for c in calls] == [None, None, None]
    assert client.token_counter == 0

    # Now verify fatal error (quota/permission/policy) stops immediately on attempt 1!
    fatal_calls: list[str] = []

    def fatal_run(cmd, **_kwargs):
        sub = cmd[2]
        if sub == "apply":
            fatal_calls.append(sub)
            return CmdResult(
                args=tuple(cmd),
                returncode=1,
                stdout="",
                stderr="Error 403: QUOTA_EXCEEDED: Quota 'CPUS' exceeded",
                duration_s=0.01,
            )
        return CmdResult(args=tuple(cmd), returncode=0, stdout="", stderr="", duration_s=0.01)

    tf_fatal = TerraformRunner(run_fn=fatal_run)
    with pytest.raises(BenchError, match="non-retryable error"):
        provision_with_failover(
            tf_fatal,
            staged,
            base_vars={"project_id": "demo-proj", "region": "us-central1", "bucket_name": f"perfbench-{RUN_ID}-12345678"},
            zones=("us-central1-a", "us-central1-b", "us-central1-c"),
            epoch=1,
            sleep_fn=clock.sleep,
            clock_fn=clock.monotonic,
        )
    assert len(fatal_calls) == 1  # Stopped at once, never tried zone b or c!


# --- Supervision: preemption epoch recovery, stale heartbeat, budget stop ---


def test_supervise_handles_preemption_and_preserves_trials(tmp_path: Path) -> None:
    client = FakeCloudClient()
    clock = _FakeClock()
    bus = FileBus(tmp_path / "bus")
    applied_epochs: list[tuple[int, str]] = []
    bus_epoch_during_apply: list[int | None] = []

    def fake_run(cmd, **_kwargs):
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "apply":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            applied_epochs.append((vd["epoch"], vd["zone"]))
            ep_doc = bus.get_json("control/epoch.json")
            bus_epoch_during_apply.append(ep_doc["epoch"] if isinstance(ep_doc, dict) else None)
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "vm"}]}))
            # Register live VMs in FakeCloudClient for this epoch
            client.instances = [
                {
                    "name": f"perfbench-{RUN_ID}-e{vd['epoch']}-sut",
                    "zone": vd["zone"],
                    "status": "RUNNING",
                    "labels": {"perfbench": "true", "perfbench-run": RUN_ID},
                },
                {
                    "name": f"perfbench-{RUN_ID}-e{vd['epoch']}-loadgen",
                    "zone": vd["zone"],
                    "status": "RUNNING",
                    "labels": {"perfbench": "true", "perfbench-run": RUN_ID},
                },
            ]
            return CmdResult(args=tuple(cmd), returncode=0, stdout="Apply complete!", stderr="", duration_s=0.01)
        if sub == "output":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            return CmdResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps(_fake_tf_outputs(vd["zone"], vd["epoch"], vd["bucket_name"])),
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(cmd)

    tf = TerraformRunner(run_fn=fake_run)
    provider = GcpProvider(
        client=client,
        tf_runner=tf,
        poll_s=10.0,
        heartbeat_timeout_s=300.0,
        backoff_s=1.0,
        clock_fn=clock.monotonic,
        wall_fn=clock.time,
        sleep_fn=clock.sleep,
    )

    work_dir = tmp_path / "work"
    job = _sample_job()
    pf = provider.preflight(
        PreflightRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, work_dir=work_dir, project="demo-proj", zones=("us-central1-a", "us-central1-b"))
    )
    prov = provider.provision(ProvisionRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, preflight=pf, work_dir=work_dir))
    bus.put_json("control/epoch.json", {"epoch": 1, "reason": "initial", "at": "2026-12-04T00:00:00Z"})
    # Trial 1 already completed before preemption!
    bus.put_json("trials/t1.json", {"trial": 1, "epoch": 1, "sut_instance_id": "10001", "units": ["t1-plaintext-rust-actix"]})

    # Simulate Spot preemption of SUT VM on poll 1, then completion on epoch 2!
    poll_count = 0
    orig_sleep = clock.sleep

    def scripted_sleep(s: float) -> None:
        nonlocal poll_count
        orig_sleep(s)
        poll_count += 1
        if poll_count == 1:
            # SUT preempted (TERMINATED)
            client.instances[0]["status"] = "TERMINATED"
        elif poll_count == 2:
            # Epoch 2 agents finish and mark complete
            bus.put_json("status/complete.json", {"ok": True})

    provider._sleep_fn = scripted_sleep
    sup = provider.supervise(
        SuperviseRequest(
            repo_root=REPO_ROOT,
            run_id=RUN_ID,
            job=job,
            bus=bus,
            preflight=pf,
            provision=prov,
            work_dir=work_dir,
            budget_usd=5.0,
            run_timeout_s=5400.0,
        )
    )
    assert sup.ok is True
    assert sup.status == "complete"
    assert sup.epochs == 2
    assert sup.preemptions == 1
    assert sup.zone == "us-central1-b"  # avoided preempted zone us-central1-a
    assert applied_epochs == [(1, "us-central1-a"), (2, "us-central1-b")]
    # control/epoch.json MUST already be at epoch 2 BEFORE replacement terraform apply runs
    assert bus_epoch_during_apply[1] == 2
    assert bus.get_json("control/epoch.json")["epoch"] == 2
    assert bus.get_json("control/epoch.json")["reason"] == "preemption"
    # Completed trial 1 marker stays intact on the bus
    assert bus.get_json("trials/t1.json")["trial"] == 1


def test_supervise_budget_stop_and_stale_heartbeat(tmp_path: Path) -> None:
    client = FakeCloudClient()
    clock = _FakeClock()
    bus = FileBus(tmp_path / "bus")

    def fake_run(cmd, **_kwargs):
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "apply":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "vm"}]}))
            client.instances = [
                {"name": f"perfbench-{RUN_ID}-e{vd['epoch']}-sut", "zone": vd["zone"], "status": "RUNNING"},
                {"name": f"perfbench-{RUN_ID}-e{vd['epoch']}-loadgen", "zone": vd["zone"], "status": "RUNNING"},
            ]
            return CmdResult(args=tuple(cmd), returncode=0, stdout="Apply complete!", stderr="", duration_s=0.01)
        if sub == "output":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            return CmdResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps(_fake_tf_outputs(vd["zone"], vd["epoch"], vd["bucket_name"])),
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(cmd)

    tf = TerraformRunner(run_fn=fake_run)
    provider = GcpProvider(
        client=client,
        tf_runner=tf,
        poll_s=60.0,
        heartbeat_timeout_s=300.0,
        clock_fn=clock.monotonic,
        wall_fn=clock.time,
        sleep_fn=clock.sleep,
    )
    work_dir = tmp_path / "work"
    job = _sample_job()
    pf = provider.preflight(
        PreflightRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, work_dir=work_dir, project="demo-proj", zones=("us-central1-a",))
    )
    prov = provider.provision(ProvisionRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, preflight=pf, work_dir=work_dir))

    # Keep heartbeats fresh on every tick, let budget cap ($0.05) trigger!
    # c4-standard-4 + c4-standard-16 spot ~= $0.5916/hr => 6 minutes ~= $0.059 > $0.05
    orig_sleep = clock.sleep

    def hb_sleep(s: float) -> None:
        orig_sleep(s)
        bus.put_json("heartbeat/sut.json", {"ts": clock.wall, "epoch": 1, "phase": "serve"})
        bus.put_json("heartbeat/loadgen.json", {"ts": clock.wall, "epoch": 1, "phase": "load"})

    provider._sleep_fn = hb_sleep
    sup = provider.supervise(
        SuperviseRequest(
            repo_root=REPO_ROOT,
            run_id=RUN_ID,
            job=job,
            bus=bus,
            preflight=pf,
            provision=prov,
            work_dir=work_dir,
            budget_usd=0.05,
            run_timeout_s=5400.0,
        )
    )
    assert sup.ok is False
    assert sup.status == "budget_exceeded"
    assert sup.estimated_cost_usd is not None and sup.estimated_cost_usd >= 0.05
    assert "budget" in (sup.error or "").lower()


# --- Destroy idempotence & loud failure tests ---


def test_destroy_is_idempotent_and_loud_on_failure_or_leftovers(tmp_path: Path) -> None:
    client = FakeCloudClient()
    destroy_calls: list[list[str]] = []
    fail_destroy = False

    def fake_run(cmd, **_kwargs):
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "destroy":
            destroy_calls.append(list(cmd))
            if fail_destroy:
                return CmdResult(args=tuple(cmd), returncode=1, stdout="", stderr="Error: network in use", duration_s=0.01)
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": []}))
            return CmdResult(args=tuple(cmd), returncode=0, stdout="Destroy complete!", stderr="", duration_s=0.01)
        raise AssertionError(cmd)

    tf = TerraformRunner(run_fn=fake_run)
    provider = GcpProvider(client=client, tf_runner=tf)
    work_dir = tmp_path / "work"

    # 1. Idempotent when nothing was ever provisioned
    res0 = provider.destroy(DestroyRequest(repo_root=REPO_ROOT, run_id=RUN_ID, work_dir=work_dir, project="demo-proj"))
    assert res0.ok is True
    assert destroy_calls == []

    # 2. Stage state with one resource, destroy succeeds cleanly, second destroy is a no-op
    staged = tf.stage_workspace(REPO_ROOT, "vm-pair", work_dir / "tf")
    tf.write_meta(staged, {"project_id": "demo-proj", "topology": "vm-pair"})
    (staged.root_dir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "google_compute_network"}]}))

    res1 = provider.destroy(DestroyRequest(repo_root=REPO_ROOT, run_id=RUN_ID, work_dir=work_dir))
    assert res1.ok is True
    assert len(destroy_calls) == 1

    res2 = provider.destroy(DestroyRequest(repo_root=REPO_ROOT, run_id=RUN_ID, work_dir=work_dir))
    assert res2.ok is True
    assert len(destroy_calls) == 1  # idempotent: did not re-run destroy on empty state

    # 3. Loud failure when terraform destroy fails AND leftover remains (assume_yes=False skips auto-sweep)
    (staged.root_dir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "google_compute_network"}]}))
    client.networks = [{"name": f"perfbench-{RUN_ID}-vpc", "description": f"perfbench run {RUN_ID} vpc"}]
    fail_destroy = True

    res3 = provider.destroy(
        DestroyRequest(repo_root=REPO_ROOT, run_id=RUN_ID, work_dir=work_dir, assume_yes=False)
    )
    assert res3.ok is False
    assert "CRITICAL" in (res3.error or "")
    assert "./bench sweep" in (res3.hint or "")
    assert len(res3.leftovers) == 1
    assert res3.leftovers[0].name == f"perfbench-{RUN_ID}-vpc"

    # 4. With assume_yes=True, failed terraform destroy triggers run-scoped fallback sweep
    res4 = provider.destroy(
        DestroyRequest(repo_root=REPO_ROOT, run_id=RUN_ID, work_dir=work_dir, assume_yes=True)
    )
    assert res4.ok is False  # Terraform failure still reported honestly
    assert "CRITICAL" in (res4.error or "")
    assert res4.leftovers == ()  # fallback sweep removed the leftover and re-audit confirmed 0
    assert f"sweep:network:perfbench-{RUN_ID}-vpc" in res4.destroyed


def test_supervise_stale_heartbeat_triggers_epoch_and_failed_status_stops(tmp_path: Path) -> None:
    client = FakeCloudClient()
    clock = _FakeClock()
    bus = FileBus(tmp_path / "bus")

    def fake_run(cmd, **_kwargs):
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "apply":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "vm"}]}))
            client.instances = [
                {"name": f"perfbench-{RUN_ID}-e{vd['epoch']}-sut", "zone": vd["zone"], "status": "RUNNING"},
                {"name": f"perfbench-{RUN_ID}-e{vd['epoch']}-loadgen", "zone": vd["zone"], "status": "RUNNING"},
            ]
            return CmdResult(args=tuple(cmd), returncode=0, stdout="Apply complete!", stderr="", duration_s=0.01)
        if sub == "output":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            return CmdResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps(_fake_tf_outputs(vd["zone"], vd["epoch"], vd["bucket_name"])),
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(cmd)

    tf = TerraformRunner(run_fn=fake_run)
    provider = GcpProvider(
        client=client,
        tf_runner=tf,
        poll_s=100.0,
        heartbeat_timeout_s=300.0,
        clock_fn=clock.monotonic,
        wall_fn=clock.time,
        sleep_fn=clock.sleep,
    )
    work_dir = tmp_path / "work"
    job = _sample_job()
    pf = provider.preflight(
        PreflightRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, work_dir=work_dir, project="demo-proj", zones=("us-central1-a", "us-central1-b"))
    )
    prov = provider.provision(ProvisionRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, preflight=pf, work_dir=work_dir))

    # Write an old ISO-8601 heartbeat (>5 min stale after 4 ticks) for sut while loadgen stays fresh
    bus.put_json("heartbeat/sut.json", {"ts": "2025-12-04T00:00:00Z", "epoch": 1, "phase": "serve"})
    bus.put_json("heartbeat/loadgen.json", {"ts": clock.wall, "epoch": 1, "phase": "load"})

    ticks = 0
    orig_sleep = clock.sleep

    def fail_on_epoch2(s: float) -> None:
        nonlocal ticks
        orig_sleep(s)
        ticks += 1
        if bus.get_json("control/epoch.json") and bus.get_json("control/epoch.json")["epoch"] == 2:
            bus.put_json(
                "status/failed.json",
                {"role": "loadgen", "epoch": 2, "phase": "conformance", "error": "body mismatch", "log_tail": "diff"},
            )

    provider._sleep_fn = fail_on_epoch2
    sup = provider.supervise(
        SuperviseRequest(
            repo_root=REPO_ROOT,
            run_id=RUN_ID,
            job=job,
            bus=bus,
            preflight=pf,
            provision=prov,
            work_dir=work_dir,
            budget_usd=5.0,
            run_timeout_s=5400.0,
        )
    )
    assert sup.ok is False
    assert sup.status == "failed"
    assert sup.epochs == 2
    assert sup.preemptions == 1
    assert sup.failed_payload is not None and sup.failed_payload["phase"] == "conformance"


def test_vm_tier_topology_passes_dependency_vars(tmp_path: Path) -> None:
    client = FakeCloudClient()
    captured_vars: dict[str, Any] = {}

    def fake_run(cmd, **_kwargs):
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "apply":
            captured_vars.update(json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8")))
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "vm"}]}))
            return CmdResult(args=tuple(cmd), returncode=0, stdout="Apply complete!", stderr="", duration_s=0.01)
        if sub == "output":
            return CmdResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps(_fake_tf_outputs(captured_vars["zone"], captured_vars["epoch"], captured_vars["bucket_name"])),
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(cmd)

    tf = TerraformRunner(run_fn=fake_run)
    provider = GcpProvider(client=client, tf_runner=tf)
    work_dir = tmp_path / "work"
    job = _sample_job(topology="vm-tier")
    pf = provider.preflight(
        PreflightRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, work_dir=work_dir, project="demo-proj", zones=("us-central1-a",))
    )
    prov = provider.provision(ProvisionRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, preflight=pf, work_dir=work_dir))
    assert prov.metadata["topology"] == "vm-tier"
    assert captured_vars["dependency_machine_type"] == "c4-standard-4"
    assert captured_vars["dependency_ports"] == [5432]
    assert captured_vars["max_run_duration_s"] == 5400
    assert (work_dir / "tf" / "vm-tier" / ".terraform.lock.hcl").is_file()


def test_placement_retries_transient_sa_propagation_in_same_zone(tmp_path: Path) -> None:
    client = FakeCloudClient()
    clock = _FakeClock()
    sleep_calls: list[float] = []
    zone_calls: list[str] = []

    def record_sleep(sec: float) -> None:
        sleep_calls.append(sec)
        clock.sleep(sec)

    outcomes = [
        (1, "", "googleapi: Error 404: Service account pb-20261204-031500-abc1234@demo.iam.gserviceaccount.com does not exist."),
        (1, "", "googleapi: Error 400: The service account pb-20261204-031500-abc1234@... was not found"),
        (0, "Apply complete!", ""),
    ]
    idx = 0

    def fake_run(cmd, **_kwargs):
        nonlocal idx
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "apply":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            zone_calls.append(vd["zone"])
            rc, out, err = outcomes[idx]
            idx += 1
            if rc == 0:
                (chdir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "vm"}]}))
            return CmdResult(args=tuple(cmd), returncode=rc, stdout=out, stderr=err, duration_s=0.01)
        if sub == "output":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            return CmdResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps(_fake_tf_outputs(vd["zone"], vd["epoch"], vd["bucket_name"])),
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(cmd)

    tf = TerraformRunner(run_fn=fake_run)
    staged = tf.stage_workspace(REPO_ROOT, "vm-pair", tmp_path / "tf")
    res = provision_with_failover(
        tf,
        staged,
        base_vars={"project_id": "demo-proj", "region": "us-central1", "bucket_name": f"perfbench-{RUN_ID}-12345678", "provisioning": "spot"},
        zones=("us-central1-a", "us-central1-b"),
        epoch=1,
        transient_retries=3,
        transient_backoff_s=20.0,
        sleep_fn=record_sleep,
        clock_fn=clock.monotonic,
    )
    assert res.zone == "us-central1-a"
    assert res.attempts == 3
    assert zone_calls == ["us-central1-a", "us-central1-a", "us-central1-a"]
    assert sleep_calls == [20.0, 20.0]

    # Exhausting 3 transient tries stops loudly instead of looping
    exhaust_calls: list[str] = []

    def always_transient(cmd, **_kwargs):
        sub = cmd[2]
        if sub == "apply":
            exhaust_calls.append(sub)
            return CmdResult(
                args=tuple(cmd),
                returncode=1,
                stdout="",
                stderr="googleapi: Error 404: Service account pb-x@demo.iam.gserviceaccount.com not found",
                duration_s=0.01,
            )
        return CmdResult(args=tuple(cmd), returncode=0, stdout="", stderr="", duration_s=0.01)

    tf_fail = TerraformRunner(run_fn=always_transient)
    with pytest.raises(BenchError, match="after 3 transient attempt"):
        provision_with_failover(
            tf_fail,
            staged,
            base_vars={"project_id": "demo-proj", "region": "us-central1", "bucket_name": f"perfbench-{RUN_ID}-12345678"},
            zones=("us-central1-a", "us-central1-b"),
            epoch=1,
            transient_retries=3,
            transient_backoff_s=20.0,
            sleep_fn=clock.sleep,
            clock_fn=clock.monotonic,
        )
    assert len(exhaust_calls) == 3


def test_collect_diagnostics_captures_serial_for_silent_hosts_and_never_raises(tmp_path: Path) -> None:
    from types import SimpleNamespace

    client = FakeCloudClient()
    sut_name = f"perfbench-{RUN_ID}-e1-sut"
    lg_name = f"perfbench-{RUN_ID}-e1-loadgen"
    client.serial_outputs[sut_name] = "[bootstrap] apt-get failed: NAT timeout\n"
    client.serial_outputs[lg_name] = "[bootstrap] loadgen started\n"

    def fake_run(cmd, **_kwargs):
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "apply":
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "vm"}]}))
            return CmdResult(args=tuple(cmd), returncode=0, stdout="Apply complete!", stderr="", duration_s=0.01)
        if sub == "output":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            return CmdResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps(_fake_tf_outputs(vd["zone"], vd["epoch"], vd["bucket_name"])),
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(cmd)

    tf = TerraformRunner(run_fn=fake_run)
    provider = GcpProvider(client=client, tf_runner=tf)
    work_dir = tmp_path / "work"
    job = _sample_job()
    pf = provider.preflight(
        PreflightRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, work_dir=work_dir, project="demo-proj", zones=("us-central1-a",))
    )
    prov = provider.provision(ProvisionRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, preflight=pf, work_dir=work_dir))

    bus = FileBus(tmp_path / "bus")
    # loadgen wrote a heartbeat; sut NEVER wrote a heartbeat
    bus.put_json("heartbeat/loadgen.json", {"ts": "2026-12-04T00:00:00Z", "epoch": 1, "phase": "tools"})

    req = SimpleNamespace(
        repo_root=REPO_ROOT,
        run_id=RUN_ID,
        work_dir=work_dir,
        bus=bus,
        project="demo-proj",
        region="us-central1",
        zone="us-central1-a",
        provision=prov,
        log=None,
    )
    saved = provider.collect_diagnostics(req)
    assert saved == [work_dir / "logs" / "serial-sut.log"]
    assert "NAT timeout" in (work_dir / "logs" / "serial-sut.log").read_text(encoding="utf-8")
    assert not (work_dir / "logs" / "serial-loadgen.log").exists()
    assert client.serial_calls == [("us-central1-a", sut_name, 1)]

    # Direct (work_dir, bus, ...) signature confirmed with core #86 works identically
    saved_direct = provider.collect_diagnostics(
        work_dir, bus, project="demo-proj", provision=prov
    )
    assert saved_direct == [work_dir / "logs" / "serial-sut.log"]

    # Must never raise even if gcloud serial fetch throws
    client.fail_serial_names.add(sut_name)
    saved2 = provider.collect_diagnostics(req)
    assert saved2 == []


def test_supervise_tcp_timeout_failure_names_firewall_rule(tmp_path: Path) -> None:
    client = FakeCloudClient()
    clock = _FakeClock()
    bus = FileBus(tmp_path / "bus")

    def fake_run(cmd, **_kwargs):
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "apply":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "vm"}]}))
            client.instances = [
                {"name": f"perfbench-{RUN_ID}-e{vd['epoch']}-sut", "zone": vd["zone"], "status": "RUNNING"},
                {"name": f"perfbench-{RUN_ID}-e{vd['epoch']}-loadgen", "zone": vd["zone"], "status": "RUNNING"},
            ]
            return CmdResult(args=tuple(cmd), returncode=0, stdout="Apply complete!", stderr="", duration_s=0.01)
        if sub == "output":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            return CmdResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps(_fake_tf_outputs(vd["zone"], vd["epoch"], vd["bucket_name"])),
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(cmd)

    tf = TerraformRunner(run_fn=fake_run)
    provider = GcpProvider(client=client, tf_runner=tf, clock_fn=clock.monotonic, wall_fn=clock.time, sleep_fn=clock.sleep)
    work_dir = tmp_path / "work"
    job = _sample_job()
    pf = provider.preflight(
        PreflightRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, work_dir=work_dir, project="demo-proj", zones=("us-central1-a",))
    )
    prov = provider.provision(ProvisionRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, preflight=pf, work_dir=work_dir))
    bus.put_json(
        "status/failed.json",
        {"role": "loadgen", "epoch": 1, "phase": "conformance", "error": "TCP connect timed out to 10.42.0.2:8080", "log_tail": ""},
    )
    sup = provider.supervise(
        SuperviseRequest(
            repo_root=REPO_ROOT,
            run_id=RUN_ID,
            job=job,
            bus=bus,
            preflight=pf,
            provision=prov,
            work_dir=work_dir,
        )
    )
    assert sup.ok is False
    assert sup.status == "failed"
    assert f"perfbench-{RUN_ID}-loadgen-to-sut" in (sup.hint or "")


# --- ADC credentials, Terraform env hygiene, and preflight REST probe tests ---


def test_terraform_env_omits_oauth_token_and_preserves_caller_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "adc.json"))
    seen_envs: list[dict[str, str]] = []

    def fake_run(cmd, *, env=None, **_kwargs):
        seen_envs.append(dict(env or {}))
        chdir = Path(cmd[1].split("=", 1)[1])
        sub = cmd[2]
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "apply":
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "vm"}]}))
            return CmdResult(args=tuple(cmd), returncode=0, stdout="Apply complete!", stderr="", duration_s=0.01)
        if sub == "output":
            return CmdResult(args=tuple(cmd), returncode=0, stdout="{}", stderr="", duration_s=0.01)
        if sub == "destroy":
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": []}))
            return CmdResult(args=tuple(cmd), returncode=0, stdout="Destroy complete!", stderr="", duration_s=0.01)
        raise AssertionError(cmd)

    tf = TerraformRunner(run_fn=fake_run)
    staged = tf.stage_workspace(REPO_ROOT, "vm-pair", tmp_path / "tf")
    tf.apply(staged, {"project_id": "demo-proj", "region": "us-central1", "zone": "us-central1-a"}, log_dir=tmp_path / "logs")
    tf.destroy(staged.root_dir, log_dir=tmp_path / "logs")

    assert len(seen_envs) >= 4
    for env in seen_envs:
        assert "GOOGLE_OAUTH_ACCESS_TOKEN" not in env
        assert "GOOGLE_APPLICATION_CREDENTIALS" not in env  # inherited unchanged from os.environ


def test_gcloud_client_adc_token_and_endpoint_probes_ok_and_401(tmp_path: Path) -> None:
    log_file = tmp_path / "gcloud.log"
    seen_cmds: list[list[str]] = []
    secret_tok = "adc-secret-token-value-999"

    def fake_run(cmd, *, log_file=None, **_kwargs):
        seen_cmds.append(list(cmd))
        assert log_file is None  # ADC token command must never log stdout to disk
        return CmdResult(args=tuple(cmd), returncode=0, stdout=secret_tok + "\n", stderr="", duration_s=0.01)

    seen_requests: list[tuple[str, str]] = []
    mode = {"status": 200}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            auth = self.headers.get("Authorization", "")
            seen_requests.append((self.path, auth))
            if mode["status"] == 200:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"items": []}')
                return
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            body = {
                "error": {
                    "code": 401,
                    "status": "UNAUTHENTICATED",
                    "message": "Request had invalid authentication credentials.",
                    "details": [{"reason": "ACCESS_TOKEN_TYPE_UNSUPPORTED"}],
                }
            }
            self.wfile.write(json.dumps(body).encode("utf-8"))

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        gc = GcloudClient(
            run_fn=fake_run,
            compute_api_base=base,
            storage_api_base=base,
            log_file=log_file,
        )
        # 1. Both Compute and Storage read-only probes succeed with ADC token
        gc.verify_adc_endpoints("demo-proj", "us-central1")
        assert seen_cmds == [["gcloud", "auth", "application-default", "print-access-token", "--quiet"]]
        assert seen_requests == [
            ("/compute/v1/projects/demo-proj/regions/us-central1", f"Bearer {secret_tok}"),
            ("/storage/v1/b?project=demo-proj&maxResults=1", f"Bearer {secret_tok}"),
        ]
        assert not log_file.exists()

        # 2. HTTP 401 ACCESS_TOKEN_TYPE_UNSUPPORTED raises BenchError with reason + ADC hint
        mode["status"] = 401
        with pytest.raises(BenchError) as exc_info:
            gc.verify_adc_endpoints("demo-proj", "us-central1")
        err = exc_info.value
        assert "401" in err.message
        assert "ACCESS_TOKEN_TYPE_UNSUPPORTED" in err.message
        assert secret_tok not in err.message
        assert "gcloud auth application-default login" in (err.hint or "")
        assert "gcloud auth login" in (err.hint or "")
    finally:
        server.shutdown()
        server.server_close()


def test_preflight_adc_401_blocks_before_provision(tmp_path: Path) -> None:
    client = FakeCloudClient(
        adc_probe_error=BenchError(
            "ADC credential check failed for Compute Engine (HTTP 401): ACCESS_TOKEN_TYPE_UNSUPPORTED",
            hint="Run `gcloud auth application-default login` (`gcloud auth login` alone is not enough).",
        )
    )
    tf_called = False

    def fail_if_tf_called(*_args, **_kwargs):
        nonlocal tf_called
        tf_called = True
        raise AssertionError("Terraform must not run when preflight ADC check fails")

    provider = GcpProvider(client=client, tf_runner=TerraformRunner(run_fn=fail_if_tf_called))
    with pytest.raises(BenchError, match="ACCESS_TOKEN_TYPE_UNSUPPORTED") as exc_info:
        provider.preflight(
            PreflightRequest(
                repo_root=REPO_ROOT,
                run_id=RUN_ID,
                job=_sample_job(),
                work_dir=tmp_path / "run",
                project="demo-proj",
                region="us-central1",
            )
        )
    assert "gcloud auth application-default login" in (exc_info.value.hint or "")
    assert tf_called is False
    assert client.mutating_calls == []
    assert not (tmp_path / "run" / "tf").exists()


def test_provision_bus_token_provider_caches_and_refreshes_on_invalidate(tmp_path: Path) -> None:
    client = FakeCloudClient()
    clock = _FakeClock()

    def fake_run(cmd, **_kwargs):
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "apply":
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": [{"type": "vm"}]}))
            return CmdResult(args=tuple(cmd), returncode=0, stdout="Apply complete!", stderr="", duration_s=0.01)
        if sub == "output":
            vd = json.loads((chdir / "terraform.tfvars.json").read_text(encoding="utf-8"))
            return CmdResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps(_fake_tf_outputs(vd["zone"], vd["epoch"], vd["bucket_name"])),
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(cmd)

    provider = GcpProvider(
        client=client,
        tf_runner=TerraformRunner(run_fn=fake_run),
        clock_fn=clock.monotonic,
        wall_fn=clock.time,
        sleep_fn=clock.sleep,
    )
    work_dir = tmp_path / "work"
    job = _sample_job()
    pf = provider.preflight(
        PreflightRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, work_dir=work_dir, project="demo-proj", zones=("us-central1-a",))
    )
    prov = provider.provision(ProvisionRequest(repo_root=REPO_ROOT, run_id=RUN_ID, job=job, preflight=pf, work_dir=work_dir))
    assert prov.token_provider is not None
    # Provision itself did not mint a token for Terraform
    assert client.token_counter == 0

    tok1 = prov.token_provider()
    tok2 = prov.token_provider()
    assert tok1 == tok2 == "fake-oauth-token-1"
    assert client.token_counter == 1

    prov.token_provider.invalidate()  # type: ignore[attr-defined]
    tok3 = prov.token_provider()
    assert tok3 == "fake-oauth-token-2"
    assert client.token_counter == 2
