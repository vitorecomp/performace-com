"""GCP cleanup audit, ownership predicate (contract 14.3), and sweep."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from helpers.common.errors import BenchError
from helpers.runner.gcp.client import CloudClient

PERFBENCH_PREFIX = "perfbench-"
PERFBENCH_SA_PREFIX = "pb-"
PERFBENCH_LABEL_KEY = "perfbench"
PERFBENCH_LABEL_VAL = "true"
PERFBENCH_RUN_LABEL_KEY = "perfbench-run"
PERFBENCH_DESC_PREFIX = "perfbench run "

LABELED_KINDS = frozenset({"instance", "disk", "bucket"})
DESCRIBED_KINDS = frozenset({"network", "subnetwork", "router", "firewall", "address", "service_account"})


@dataclass(frozen=True)
class OwnedResource:
    """One GCP resource verified as owned by perfbench via both 14.3 conditions."""

    kind: str
    name: str
    location: str = ""
    parent: str = ""
    run_id: str | None = None
    extra: tuple[tuple[str, str], ...] = ()

    def describe(self) -> str:
        loc = f" ({self.location})" if self.location else ""
        parent = f" [router={self.parent}]" if self.parent else ""
        return f"{self.kind}: {self.name}{loc}{parent}"


@dataclass(frozen=True)
class SweepResult:
    """Result of an audit or sweep operation."""

    project_id: str
    run_id: str | None
    found: tuple[OwnedResource, ...] = ()
    deleted: tuple[OwnedResource, ...] = ()
    errors: tuple[str, ...] = ()
    dry_run: bool = True

    @property
    def clean(self) -> bool:
        if self.errors:
            return False
        if self.dry_run:
            return len(self.found) == 0
        return len(self.found) == len(self.deleted)


def _basename(value: Any) -> str:
    text = str(value or "").strip()
    return text.rsplit("/", 1)[-1] if "/" in text else text


def _description_matches_run(desc: str, run_id: str | None) -> bool:
    if not desc.startswith(PERFBENCH_DESC_PREFIX):
        return False
    if run_id is None:
        return True
    rest = desc[len(PERFBENCH_DESC_PREFIX) :]
    if rest == run_id:
        return True
    return rest.startswith(f"{run_id} ") or rest.startswith(f"{run_id}\t")


def _extract_run_id_from_desc(desc: str) -> str | None:
    if not desc.startswith(PERFBENCH_DESC_PREFIX):
        return None
    rest = desc[len(PERFBENCH_DESC_PREFIX) :].strip()
    return rest.split()[0] if rest else None


def is_owned_resource(
    kind: str,
    resource: Mapping[str, Any],
    *,
    run_id: str | None = None,
) -> bool:
    """Contract 14.3 ownership predicate: BOTH conditions MUST hold.

    1. Name condition:
       - service_account: account id (local part of email) starts with ``pb-``
         (and equals ``pb-<run_id>`` when scoped to ``run_id``).
       - all other kinds: name starts with ``perfbench-`` (and equals
         ``perfbench-<run_id>`` or starts with ``perfbench-<run_id>-`` when
         scoped to ``run_id``).
    2. Ownership metadata condition:
       - labeled kinds (instance, disk, bucket): ``labels["perfbench"] == "true"``
         (and ``labels["perfbench-run"] == run_id`` when scoped to ``run_id``).
       - non-labeled kinds (network, subnetwork, router, firewall, address,
         service_account): ``description`` starts with ``"perfbench run "``
         (and names ``run_id`` right after when scoped to ``run_id``).
    """
    if kind == "service_account":
        email = str(resource.get("email") or "").strip()
        account_id = (
            email.split("@", 1)[0]
            if "@" in email
            else str(resource.get("account_id") or resource.get("name") or "").strip()
        )
        if not account_id.startswith(PERFBENCH_SA_PREFIX):
            return False
        if run_id is not None and account_id != f"{PERFBENCH_SA_PREFIX}{run_id}":
            return False
        desc = str(resource.get("description") or "")
        return _description_matches_run(desc, run_id)

    name = str(resource.get("name") or "").strip()
    if not name.startswith(PERFBENCH_PREFIX):
        return False
    if run_id is not None:
        scoped = f"{PERFBENCH_PREFIX}{run_id}"
        if name != scoped and not name.startswith(f"{scoped}-"):
            return False

    if kind in LABELED_KINDS:
        labels = resource.get("labels")
        if not isinstance(labels, Mapping):
            return False
        if str(labels.get(PERFBENCH_LABEL_KEY) or "") != PERFBENCH_LABEL_VAL:
            return False
        if run_id is not None and str(labels.get(PERFBENCH_RUN_LABEL_KEY) or "") != run_id:
            return False
        return True

    if kind in DESCRIBED_KINDS:
        desc = str(resource.get("description") or "")
        return _description_matches_run(desc, run_id)

    return False


def audit_leftovers(
    client: CloudClient,
    project_id: str,
    *,
    run_id: str | None = None,
) -> list[OwnedResource]:
    """List every perfbench-owned GCP resource in project_id (optionally for one run_id)."""
    found: list[OwnedResource] = []

    for inst in client.list_instances(project_id):
        if is_owned_resource("instance", inst, run_id=run_id):
            labels = inst.get("labels") or {}
            found.append(
                OwnedResource(
                    kind="instance",
                    name=str(inst["name"]),
                    location=_basename(inst.get("zone")),
                    run_id=str(labels.get(PERFBENCH_RUN_LABEL_KEY) or "") or None,
                )
            )

    for disk in client.list_disks(project_id):
        if is_owned_resource("disk", disk, run_id=run_id):
            labels = disk.get("labels") or {}
            found.append(
                OwnedResource(
                    kind="disk",
                    name=str(disk["name"]),
                    location=_basename(disk.get("zone")),
                    run_id=str(labels.get(PERFBENCH_RUN_LABEL_KEY) or "") or None,
                )
            )

    for router in client.list_routers(project_id):
        if is_owned_resource("router", router, run_id=run_id):
            r_name = str(router["name"])
            r_reg = _basename(router.get("region"))
            r_run = _extract_run_id_from_desc(str(router.get("description") or ""))
            nats = router.get("nats") or []
            for nat in nats:
                if not isinstance(nat, Mapping):
                    continue
                n_name = str(nat.get("name") or "").strip()
                if not n_name.startswith(PERFBENCH_PREFIX):
                    continue
                if run_id is not None and not (
                    n_name == f"{PERFBENCH_PREFIX}{run_id}"
                    or n_name.startswith(f"{PERFBENCH_PREFIX}{run_id}-")
                ):
                    continue
                found.append(
                    OwnedResource(
                        kind="nat",
                        name=n_name,
                        location=r_reg,
                        parent=r_name,
                        run_id=r_run,
                    )
                )
            found.append(
                OwnedResource(
                    kind="router",
                    name=r_name,
                    location=r_reg,
                    run_id=r_run,
                )
            )

    for fw in client.list_firewalls(project_id):
        if is_owned_resource("firewall", fw, run_id=run_id):
            found.append(
                OwnedResource(
                    kind="firewall",
                    name=str(fw["name"]),
                    run_id=_extract_run_id_from_desc(str(fw.get("description") or "")),
                )
            )

    for addr in client.list_addresses(project_id):
        if is_owned_resource("address", addr, run_id=run_id):
            found.append(
                OwnedResource(
                    kind="address",
                    name=str(addr["name"]),
                    location=_basename(addr.get("region")),
                    run_id=_extract_run_id_from_desc(str(addr.get("description") or "")),
                )
            )

    for sub in client.list_subnetworks(project_id):
        if is_owned_resource("subnetwork", sub, run_id=run_id):
            found.append(
                OwnedResource(
                    kind="subnetwork",
                    name=str(sub["name"]),
                    location=_basename(sub.get("region")),
                    run_id=_extract_run_id_from_desc(str(sub.get("description") or "")),
                )
            )

    for net in client.list_networks(project_id):
        if is_owned_resource("network", net, run_id=run_id):
            found.append(
                OwnedResource(
                    kind="network",
                    name=str(net["name"]),
                    run_id=_extract_run_id_from_desc(str(net.get("description") or "")),
                )
            )

    for bucket in client.list_buckets(project_id):
        if is_owned_resource("bucket", bucket, run_id=run_id):
            labels = bucket.get("labels") or {}
            found.append(
                OwnedResource(
                    kind="bucket",
                    name=str(bucket["name"]),
                    location=str(bucket.get("location") or ""),
                    run_id=str(labels.get(PERFBENCH_RUN_LABEL_KEY) or "") or None,
                )
            )

    for sa in client.list_service_accounts(project_id):
        if is_owned_resource("service_account", sa, run_id=run_id):
            found.append(
                OwnedResource(
                    kind="service_account",
                    name=str(sa.get("email") or ""),
                    run_id=_extract_run_id_from_desc(str(sa.get("description") or "")),
                )
            )

    return found


_DELETE_ORDER: dict[str, int] = {
    "instance": 10,
    "disk": 20,
    "nat": 30,
    "router": 40,
    "firewall": 50,
    "address": 60,
    "subnetwork": 70,
    "network": 80,
    "bucket": 90,
    "service_account": 100,
}


def _delete_one(client: CloudClient, project_id: str, res: OwnedResource) -> None:
    if res.kind == "instance":
        client.delete_instance(project_id, res.location, res.name)
    elif res.kind == "disk":
        client.delete_disk(project_id, res.location, res.name)
    elif res.kind == "nat":
        client.delete_router_nat(project_id, res.location, res.parent, res.name)
    elif res.kind == "router":
        client.delete_router(project_id, res.location, res.name)
    elif res.kind == "firewall":
        client.delete_firewall(project_id, res.name)
    elif res.kind == "address":
        client.delete_address(project_id, res.location, res.name)
    elif res.kind == "subnetwork":
        client.delete_subnetwork(project_id, res.location, res.name)
    elif res.kind == "network":
        client.delete_network(project_id, res.name)
    elif res.kind == "bucket":
        client.delete_bucket(project_id, res.name)
    elif res.kind == "service_account":
        client.delete_service_account(project_id, res.name)
    else:
        raise BenchError(f"Unsupported resource kind for deletion: {res.kind!r}")


def sweep(
    client: CloudClient,
    project_id: str,
    *,
    run_id: str | None = None,
    delete: bool = False,
) -> SweepResult:
    """Find (and only when delete=True, delete) perfbench-owned GCP leftovers.

    Deleting anything outside Terraform requires explicit ``delete=True``
    (wired to ``--yes`` in the CLI per contract 14.3).
    """
    found = audit_leftovers(client, project_id, run_id=run_id)
    if not delete or not found:
        return SweepResult(
            project_id=project_id,
            run_id=run_id,
            found=tuple(found),
            deleted=(),
            errors=(),
            dry_run=not delete,
        )

    ordered = sorted(found, key=lambda r: (_DELETE_ORDER.get(r.kind, 999), r.name))
    deleted: list[OwnedResource] = []
    errors: list[str] = []
    for res in ordered:
        try:
            _delete_one(client, project_id, res)
            deleted.append(res)
        except Exception as exc:
            errors.append(f"Failed to delete {res.describe()}: {exc}")

    return SweepResult(
        project_id=project_id,
        run_id=run_id,
        found=tuple(found),
        deleted=tuple(deleted),
        errors=tuple(errors),
        dry_run=False,
    )
