"""Tests for contract 14.3 ownership predicate, cleanup audit, and sweep safety."""

from __future__ import annotations

import pytest

from helpers.common.errors import BenchError
from helpers.common.proc import CmdResult
from helpers.runner.gcp.cleanup import audit_leftovers, is_owned_resource, sweep
from helpers.runner.gcp.client import GcloudClient
from tests.gcp.fakes import FakeCloudClient

RUN_A = "20261204-031500-abc1234"
RUN_B = "20261204-041500-def5678"
RUN_A_PREFIX_LOOKALIKE = "20261204-031500-abc12345"


def _populated_client() -> FakeCloudClient:
    """Populate fake project with owned RUN_A resources, RUN_B resources, and adversarial look-alikes."""
    return FakeCloudClient(
        instances=[
            # Legitimate RUN_A instance
            {
                "name": f"perfbench-{RUN_A}-e1-sut",
                "zone": "projects/demo-proj/zones/us-central1-a",
                "status": "RUNNING",
                "labels": {"perfbench": "true", "perfbench-run": RUN_A},
            },
            # Legitimate RUN_B instance
            {
                "name": f"perfbench-{RUN_B}-e1-sut",
                "zone": "projects/demo-proj/zones/us-central1-b",
                "status": "RUNNING",
                "labels": {"perfbench": "true", "perfbench-run": RUN_B},
            },
            # Look-alike: right prefix, NO label
            {
                "name": "perfbench-prod-db",
                "zone": "projects/demo-proj/zones/us-central1-a",
                "status": "RUNNING",
                "labels": {},
            },
            # Look-alike: right prefix, label=false
            {
                "name": f"perfbench-{RUN_A}-not-ours",
                "zone": "projects/demo-proj/zones/us-central1-a",
                "status": "RUNNING",
                "labels": {"perfbench": "false", "perfbench-run": RUN_A},
            },
            # Look-alike: wrong prefix, HAS label
            {
                "name": "prod-db",
                "zone": "projects/demo-proj/zones/us-central1-a",
                "status": "RUNNING",
                "labels": {"perfbench": "true", "perfbench-run": RUN_A},
            },
            # Look-alike: substring perfbench- not at start
            {
                "name": f"my-perfbench-{RUN_A}-sut",
                "zone": "projects/demo-proj/zones/us-central1-a",
                "status": "RUNNING",
                "labels": {"perfbench": "true", "perfbench-run": RUN_A},
            },
            # Look-alike: run_id prefix collision (abc12345 vs abc1234)
            {
                "name": f"perfbench-{RUN_A_PREFIX_LOOKALIKE}-e1-sut",
                "zone": "projects/demo-proj/zones/us-central1-a",
                "status": "RUNNING",
                "labels": {"perfbench": "true", "perfbench-run": RUN_A_PREFIX_LOOKALIKE},
            },
        ],
        disks=[
            {
                "name": f"perfbench-{RUN_A}-e1-sut",
                "zone": "us-central1-a",
                "labels": {"perfbench": "true", "perfbench-run": RUN_A},
            },
            {
                "name": "perfbench-legacy-disk",
                "zone": "us-central1-a",
                "labels": {},
            },
            {
                "name": "app-data-disk",
                "zone": "us-central1-a",
                "labels": {"perfbench": "true"},
            },
        ],
        routers=[
            {
                "name": f"perfbench-{RUN_A}-router",
                "region": "https://www.googleapis.com/compute/v1/projects/demo-proj/regions/us-central1",
                "description": f"perfbench run {RUN_A} (rust-vs-zig-http) cloud router",
                "nats": [
                    {"name": f"perfbench-{RUN_A}-nat"},
                    {"name": "unrelated-nat"},
                ],
            },
            # Look-alike router: right prefix, wrong description
            {
                "name": "perfbench-shared-router",
                "region": "us-central1",
                "description": "shared corp router",
                "nats": [{"name": "perfbench-shared-nat"}],
            },
            # Look-alike router: wrong prefix, matching description
            {
                "name": "corp-router",
                "region": "us-central1",
                "description": f"perfbench run {RUN_A}",
                "nats": [{"name": f"perfbench-{RUN_A}-sneaky-nat"}],
            },
        ],
        firewalls=[
            {
                "name": f"perfbench-{RUN_A}-loadgen-to-sut",
                "description": f"perfbench run {RUN_A} (rust-vs-zig-http) loadgen to sut",
            },
            {
                "name": "perfbench-allow-ssh-manual",
                "description": "manual rule",
            },
            {
                "name": "default-allow-internal",
                "description": f"perfbench run {RUN_A}",
            },
        ],
        subnetworks=[
            {
                "name": f"perfbench-{RUN_A}-subnet",
                "region": "us-central1",
                "description": f"perfbench run {RUN_A} (rust-vs-zig-http) private subnet",
            },
            {
                "name": "perfbench-prod-subnet",
                "region": "us-central1",
                "description": "production subnet",
            },
        ],
        networks=[
            {
                "name": f"perfbench-{RUN_A}-vpc",
                "description": f"perfbench run {RUN_A} (rust-vs-zig-http) private vpc",
            },
            {
                "name": "perfbench-corp-vpc",
                "description": "shared vpc",
            },
            {
                "name": "default",
                "description": f"perfbench run {RUN_A}",
            },
        ],
        addresses=[
            {
                "name": f"perfbench-{RUN_A}-addr",
                "region": "us-central1",
                "description": f"perfbench run {RUN_A}",
            },
            {
                "name": "perfbench-static-ip",
                "region": "us-central1",
                "description": "production ingress IP",
            },
        ],
        buckets=[
            {
                "name": f"perfbench-{RUN_A}-1234abcd",
                "location": "US-CENTRAL1",
                "labels": {"perfbench": "true", "perfbench-run": RUN_A},
            },
            {
                "name": "perfbench-backups",
                "location": "US-CENTRAL1",
                "labels": {},
            },
            {
                "name": "company-data-bucket",
                "location": "US-CENTRAL1",
                "labels": {"perfbench": "true"},
            },
        ],
        service_accounts=[
            {
                "email": f"pb-{RUN_A}@demo-proj.iam.gserviceaccount.com",
                "description": f"perfbench run {RUN_A} (rust-vs-zig-http)",
            },
            # Look-alike SA: pb- prefix, wrong description
            {
                "email": "pb-billing@demo-proj.iam.gserviceaccount.com",
                "description": "platform billing automation",
            },
            # Look-alike SA: wrong prefix, matching description
            {
                "email": "deployer@demo-proj.iam.gserviceaccount.com",
                "description": f"perfbench run {RUN_A}",
            },
            # Look-alike SA: prefix collision run id
            {
                "email": f"pb-{RUN_A_PREFIX_LOOKALIKE}@demo-proj.iam.gserviceaccount.com",
                "description": f"perfbench run {RUN_A_PREFIX_LOOKALIKE}",
            },
        ],
    )


def test_ownership_predicate_requires_both_conditions() -> None:
    # Labeled kinds: name prefix AND perfbench=true label
    assert is_owned_resource("instance", {"name": f"perfbench-{RUN_A}-sut", "labels": {"perfbench": "true"}})
    assert not is_owned_resource("instance", {"name": f"perfbench-{RUN_A}-sut", "labels": {}})
    assert not is_owned_resource("instance", {"name": f"perfbench-{RUN_A}-sut", "labels": {"perfbench": "false"}})
    assert not is_owned_resource("instance", {"name": "other-vm", "labels": {"perfbench": "true"}})
    assert not is_owned_resource("bucket", {"name": "perfbench-backups", "labels": {}})
    assert not is_owned_resource("bucket", {"name": "corp-bucket", "labels": {"perfbench": "true"}})
    assert not is_owned_resource("disk", {"name": "perfbench-db", "labels": None})

    # Non-labeled kinds: name prefix AND description starts with "perfbench run "
    assert is_owned_resource("network", {"name": f"perfbench-{RUN_A}-vpc", "description": f"perfbench run {RUN_A}"})
    assert not is_owned_resource("network", {"name": f"perfbench-{RUN_A}-vpc", "description": "perfbench-run wrong"})
    assert not is_owned_resource("network", {"name": "corp-vpc", "description": f"perfbench run {RUN_A}"})
    assert not is_owned_resource("firewall", {"name": "perfbench-ssh", "description": ""})

    # Service account: pb- prefix AND description starts with "perfbench run "
    assert is_owned_resource(
        "service_account",
        {"email": f"pb-{RUN_A}@p.iam.gserviceaccount.com", "description": f"perfbench run {RUN_A}"},
    )
    assert not is_owned_resource(
        "service_account",
        {"email": "pb-admin@p.iam.gserviceaccount.com", "description": "admin"},
    )
    assert not is_owned_resource(
        "service_account",
        {"email": "admin@p.iam.gserviceaccount.com", "description": f"perfbench run {RUN_A}"},
    )

    # Scoped run_id must NOT match a look-alike run_id with extra suffix characters
    assert not is_owned_resource(
        "instance",
        {
            "name": f"perfbench-{RUN_A_PREFIX_LOOKALIKE}-e1-sut",
            "labels": {"perfbench": "true", "perfbench-run": RUN_A_PREFIX_LOOKALIKE},
        },
        run_id=RUN_A,
    )
    assert not is_owned_resource(
        "network",
        {
            "name": f"perfbench-{RUN_A_PREFIX_LOOKALIKE}-vpc",
            "description": f"perfbench run {RUN_A_PREFIX_LOOKALIKE} (slug)",
        },
        run_id=RUN_A,
    )


def test_audit_leftovers_scoped_and_unscoped() -> None:
    client = _populated_client()

    scoped = audit_leftovers(client, "demo-proj", run_id=RUN_A)
    scoped_pairs = {(r.kind, r.name) for r in scoped}
    assert scoped_pairs == {
        ("instance", f"perfbench-{RUN_A}-e1-sut"),
        ("disk", f"perfbench-{RUN_A}-e1-sut"),
        ("nat", f"perfbench-{RUN_A}-nat"),
        ("router", f"perfbench-{RUN_A}-router"),
        ("firewall", f"perfbench-{RUN_A}-loadgen-to-sut"),
        ("address", f"perfbench-{RUN_A}-addr"),
        ("subnetwork", f"perfbench-{RUN_A}-subnet"),
        ("network", f"perfbench-{RUN_A}-vpc"),
        ("bucket", f"perfbench-{RUN_A}-1234abcd"),
        ("service_account", f"pb-{RUN_A}@demo-proj.iam.gserviceaccount.com"),
    }

    # Unscoped includes RUN_A, RUN_B, and RUN_A_PREFIX_LOOKALIKE (all legitimately owned),
    # and STILL excludes every look-alike that fails either condition.
    unscoped = audit_leftovers(client, "demo-proj")
    unscoped_names = {r.name for r in unscoped}
    for forbidden in (
        "perfbench-prod-db",
        f"perfbench-{RUN_A}-not-ours",
        "prod-db",
        f"my-perfbench-{RUN_A}-sut",
        "perfbench-legacy-disk",
        "app-data-disk",
        "unrelated-nat",
        "perfbench-shared-router",
        "perfbench-shared-nat",
        "corp-router",
        f"perfbench-{RUN_A}-sneaky-nat",
        "perfbench-allow-ssh-manual",
        "default-allow-internal",
        "perfbench-prod-subnet",
        "perfbench-corp-vpc",
        "default",
        "perfbench-static-ip",
        "perfbench-backups",
        "company-data-bucket",
        "pb-billing@demo-proj.iam.gserviceaccount.com",
        "deployer@demo-proj.iam.gserviceaccount.com",
    ):
        assert forbidden not in unscoped_names


def test_sweep_dry_run_deletes_nothing_and_yes_deletes_in_dependency_order() -> None:
    client = _populated_client()

    dry = sweep(client, "demo-proj", run_id=RUN_A, delete=False)
    assert dry.dry_run is True
    assert dry.clean is False
    assert len(dry.found) == 10
    assert len(dry.deleted) == 0
    assert client.deleted_calls == []

    real = sweep(client, "demo-proj", run_id=RUN_A, delete=True)
    assert real.dry_run is False
    assert real.clean is True
    assert real.errors == ()
    assert len(real.deleted) == 10

    kinds_order = [call[0] for call in client.deleted_calls]
    assert kinds_order == [
        "instance",
        "disk",
        "nat",
        "router",
        "firewall",
        "address",
        "subnetwork",
        "network",
        "bucket",
        "service_account",
    ]
    # Look-alikes and RUN_B must remain completely untouched
    remaining_instances = {i["name"] for i in client.instances}
    assert "perfbench-prod-db" in remaining_instances
    assert "prod-db" in remaining_instances
    assert f"perfbench-{RUN_B}-e1-sut" in remaining_instances


def test_sweep_reports_deletion_errors_loudly() -> None:
    client = _populated_client()
    client.fail_delete_names.add(f"perfbench-{RUN_A}-vpc")

    res = sweep(client, "demo-proj", run_id=RUN_A, delete=True)
    assert res.clean is False
    assert len(res.errors) == 1
    assert f"perfbench-{RUN_A}-vpc" in res.errors[0]


def test_gcloud_client_delete_defense_in_depth() -> None:
    called: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        called.append(list(cmd))
        return CmdResult(args=tuple(cmd), returncode=0, stdout="", stderr="", duration_s=0.01)

    gc = GcloudClient(run_fn=fake_run)
    with pytest.raises(BenchError, match="Refusing to delete instance"):
        gc.delete_instance("demo-proj", "us-central1-a", "prod-db")
    with pytest.raises(BenchError, match="Refusing to delete bucket"):
        gc.delete_bucket("demo-proj", "company-data")
    with pytest.raises(BenchError, match="Refusing to delete service account"):
        gc.delete_service_account("demo-proj", "admin@demo-proj.iam.gserviceaccount.com")
    assert called == []
