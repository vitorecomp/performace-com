"""Shared fake CloudClient and helpers for tests/gcp/."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class FakeCloudClient:
    """In-memory fake implementing helpers.runner.gcp.client.CloudClient."""

    tools: set[str] = field(default_factory=lambda: {"gcloud", "terraform"})
    account: str | None = "bench-tester@example.invalid"
    token_prefix: str = "fake-oauth-token"
    token_counter: int = 0
    projects: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            "demo-proj": {"projectId": "demo-proj", "lifecycleState": "ACTIVE"}
        }
    )
    enabled_services: set[str] = field(
        default_factory=lambda: {
            "compute.googleapis.com",
            "storage.googleapis.com",
            "iam.googleapis.com",
        }
    )
    quotas: dict[str, dict[str, dict[str, float]]] = field(
        default_factory=lambda: {
            "us-central1": {
                "CPUS": {"limit": 200.0, "usage": 0.0},
                "PREEMPTIBLE_CPUS": {"limit": 0.0, "usage": 0.0},
                "NETWORKS": {"limit": 10.0, "usage": 1.0},
                "ROUTERS": {"limit": 10.0, "usage": 0.0},
            }
        }
    )
    machine_zones: dict[tuple[str, str], list[str]] = field(
        default_factory=lambda: {
            ("us-central1", "c4-standard-4"): [
                "us-central1-a",
                "us-central1-b",
                "us-central1-c",
                "us-central1-f",
            ],
            ("us-central1", "c4-standard-16"): [
                "us-central1-a",
                "us-central1-b",
                "us-central1-c",
                "us-central1-f",
            ],
        }
    )

    instances: list[dict[str, Any]] = field(default_factory=list)
    disks: list[dict[str, Any]] = field(default_factory=list)
    networks: list[dict[str, Any]] = field(default_factory=list)
    subnetworks: list[dict[str, Any]] = field(default_factory=list)
    routers: list[dict[str, Any]] = field(default_factory=list)
    firewalls: list[dict[str, Any]] = field(default_factory=list)
    addresses: list[dict[str, Any]] = field(default_factory=list)
    buckets: list[dict[str, Any]] = field(default_factory=list)
    service_accounts: list[dict[str, Any]] = field(default_factory=list)

    deleted_calls: list[tuple[str, ...]] = field(default_factory=list)
    fail_delete_names: set[str] = field(default_factory=set)
    mutating_calls: list[str] = field(default_factory=list)
    serial_outputs: dict[str, str] = field(default_factory=dict)
    serial_calls: list[tuple[str, str, int]] = field(default_factory=list)
    fail_serial_names: set[str] = field(default_factory=set)
    adc_probe_calls: list[tuple[str, str]] = field(default_factory=list)
    adc_probe_error: Exception | None = None

    def which(self, tool: str) -> str | None:
        return f"/usr/bin/{tool}" if tool in self.tools else None

    def active_account(self) -> str | None:
        return self.account

    def print_access_token(self) -> str:
        self.token_counter += 1
        return f"{self.token_prefix}-{self.token_counter}"

    def verify_adc_endpoints(self, project_id: str, region: str) -> None:
        self.adc_probe_calls.append((project_id, region))
        if self.adc_probe_error is not None:
            raise self.adc_probe_error

    def describe_project(self, project_id: str) -> dict[str, Any] | None:
        return self.projects.get(project_id)

    def list_enabled_services(self, project_id: str) -> set[str]:
        return set(self.enabled_services)

    def describe_region_quotas(self, project_id: str, region: str) -> dict[str, dict[str, float]]:
        return dict(self.quotas.get(region, {}))

    def list_machine_type_zones(
        self, project_id: str, region: str, machine_type: str
    ) -> list[str]:
        return list(self.machine_zones.get((region, machine_type), []))

    def list_instances(self, project_id: str) -> list[dict[str, Any]]:
        return list(self.instances)

    def list_disks(self, project_id: str) -> list[dict[str, Any]]:
        return list(self.disks)

    def list_networks(self, project_id: str) -> list[dict[str, Any]]:
        return list(self.networks)

    def list_subnetworks(self, project_id: str) -> list[dict[str, Any]]:
        return list(self.subnetworks)

    def list_routers(self, project_id: str) -> list[dict[str, Any]]:
        return list(self.routers)

    def list_firewalls(self, project_id: str) -> list[dict[str, Any]]:
        return list(self.firewalls)

    def list_addresses(self, project_id: str) -> list[dict[str, Any]]:
        return list(self.addresses)

    def list_buckets(self, project_id: str) -> list[dict[str, Any]]:
        return list(self.buckets)

    def list_service_accounts(self, project_id: str) -> list[dict[str, Any]]:
        return list(self.service_accounts)

    def _record_delete(self, kind: str, *parts: str) -> None:
        self.mutating_calls.append(f"delete:{kind}:{parts[-1]}")
        if parts[-1] in self.fail_delete_names:
            raise RuntimeError(f"Simulated delete failure on {kind} {parts[-1]}")
        self.deleted_calls.append((kind, *parts))

    def delete_instance(self, project_id: str, zone: str, name: str) -> None:
        self._record_delete("instance", zone, name)
        self.instances = [x for x in self.instances if x.get("name") != name]

    def delete_disk(self, project_id: str, zone: str, name: str) -> None:
        self._record_delete("disk", zone, name)
        self.disks = [x for x in self.disks if x.get("name") != name]

    def delete_router_nat(self, project_id: str, region: str, router: str, name: str) -> None:
        self._record_delete("nat", region, router, name)

    def delete_router(self, project_id: str, region: str, name: str) -> None:
        self._record_delete("router", region, name)
        self.routers = [x for x in self.routers if x.get("name") != name]

    def delete_firewall(self, project_id: str, name: str) -> None:
        self._record_delete("firewall", name)
        self.firewalls = [x for x in self.firewalls if x.get("name") != name]

    def delete_subnetwork(self, project_id: str, region: str, name: str) -> None:
        self._record_delete("subnetwork", region, name)
        self.subnetworks = [x for x in self.subnetworks if x.get("name") != name]

    def delete_network(self, project_id: str, name: str) -> None:
        self._record_delete("network", name)
        self.networks = [x for x in self.networks if x.get("name") != name]

    def delete_address(self, project_id: str, region: str, name: str) -> None:
        self._record_delete("address", region, name)
        self.addresses = [x for x in self.addresses if x.get("name") != name]

    def delete_bucket(self, project_id: str, name: str) -> None:
        self._record_delete("bucket", name)
        self.buckets = [x for x in self.buckets if x.get("name") != name]

    def delete_service_account(self, project_id: str, email: str) -> None:
        self._record_delete("service_account", email)
        self.service_accounts = [x for x in self.service_accounts if x.get("email") != email]

    def get_serial_port_output(
        self, project_id: str, zone: str, name: str, *, port: int = 1
    ) -> str:
        self.serial_calls.append((zone, name, port))
        if name in self.fail_serial_names:
            raise RuntimeError(f"Simulated serial failure for {name}")
        return self.serial_outputs.get(name, "")
