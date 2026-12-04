"""Thin gcloud subprocess client with a testable Protocol boundary.

Every gcloud call in helpers/runner/gcp goes through GcloudClient. Unit tests
substitute a FakeCloudClient implementing CloudClient without ever invoking
real cloud CLIs.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from helpers.common.errors import BenchError
from helpers.common.proc import CmdResult, run as proc_run

_STANDARD_ZONE_RE = re.compile(r"^[a-z]+-[a-z]+[0-9]+-[a-z]$")
_PERFBENCH_NAME_PREFIX = "perfbench-"
_PERFBENCH_SA_PREFIX = "pb-"


class CloudClient(Protocol):
    """Protocol for all gcloud interactions (implemented by GcloudClient and test fakes)."""

    def which(self, tool: str) -> str | None: ...
    def active_account(self) -> str | None: ...
    def print_access_token(self) -> str: ...
    def describe_project(self, project_id: str) -> dict[str, Any] | None: ...
    def list_enabled_services(self, project_id: str) -> set[str]: ...
    def describe_region_quotas(self, project_id: str, region: str) -> dict[str, dict[str, float]]: ...
    def list_machine_type_zones(
        self, project_id: str, region: str, machine_type: str
    ) -> list[str]: ...
    def list_instances(self, project_id: str) -> list[dict[str, Any]]: ...
    def list_disks(self, project_id: str) -> list[dict[str, Any]]: ...
    def list_networks(self, project_id: str) -> list[dict[str, Any]]: ...
    def list_subnetworks(self, project_id: str) -> list[dict[str, Any]]: ...
    def list_routers(self, project_id: str) -> list[dict[str, Any]]: ...
    def list_firewalls(self, project_id: str) -> list[dict[str, Any]]: ...
    def list_addresses(self, project_id: str) -> list[dict[str, Any]]: ...
    def list_buckets(self, project_id: str) -> list[dict[str, Any]]: ...
    def list_service_accounts(self, project_id: str) -> list[dict[str, Any]]: ...
    def delete_instance(self, project_id: str, zone: str, name: str) -> None: ...
    def delete_disk(self, project_id: str, zone: str, name: str) -> None: ...
    def delete_router_nat(self, project_id: str, region: str, router: str, name: str) -> None: ...
    def delete_router(self, project_id: str, region: str, name: str) -> None: ...
    def delete_firewall(self, project_id: str, name: str) -> None: ...
    def delete_subnetwork(self, project_id: str, region: str, name: str) -> None: ...
    def delete_network(self, project_id: str, name: str) -> None: ...
    def delete_address(self, project_id: str, region: str, name: str) -> None: ...
    def delete_bucket(self, project_id: str, name: str) -> None: ...
    def delete_service_account(self, project_id: str, email: str) -> None: ...
    def get_serial_port_output(
        self, project_id: str, zone: str, name: str, *, port: int = 1
    ) -> str: ...


def _assert_perfbench_name(kind: str, name: str) -> None:
    if not name or not name.startswith(_PERFBENCH_NAME_PREFIX):
        raise BenchError(
            f"Refusing to delete {kind} {name!r}: name does not start with "
            f"{_PERFBENCH_NAME_PREFIX!r}.",
            hint="Only perfbench-owned resources may be deleted.",
        )


def _assert_perfbench_sa(email: str) -> None:
    local_part = email.split("@", 1)[0] if "@" in email else ""
    if not local_part.startswith(_PERFBENCH_SA_PREFIX):
        raise BenchError(
            f"Refusing to delete service account {email!r}: account id does not start with "
            f"{_PERFBENCH_SA_PREFIX!r}.",
            hint="Only perfbench-owned service accounts (pb-<run_id>) may be deleted.",
        )


def _parse_json_list(raw: str, action: str) -> list[dict[str, Any]]:
    text = raw.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BenchError(f"Unexpected non-JSON output from {action}: {exc}") from exc
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


class GcloudClient:
    """Production CloudClient executing gcloud via helpers.common.proc.run."""

    def __init__(
        self,
        *,
        run_fn: Callable[..., CmdResult] | None = None,
        which_fn: Callable[[str], str | None] | None = None,
        log_file: Path | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        self._run = run_fn or proc_run
        self._which = which_fn or shutil.which
        self._log_file = log_file
        self._timeout_s = timeout_s

    def _exec(
        self,
        args: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        redact_stdout: bool = False,
    ) -> CmdResult:
        cmd = ["gcloud", *args]
        res = self._run(
            cmd,
            timeout_s=timeout_s or self._timeout_s,
            check=False,
            log_file=None if redact_stdout else self._log_file,
        )
        if check and (res.timed_out or res.returncode != 0):
            detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
            raise BenchError(
                f"gcloud {' '.join(args[:3])} failed: {detail}",
                hint="Check gcloud authentication, project permissions, and network connectivity.",
            )
        return res

    def which(self, tool: str) -> str | None:
        return self._which(tool)

    def active_account(self) -> str | None:
        res = self._exec(
            ["auth", "list", "--filter=status:ACTIVE", "--format=value(account)", "--quiet"],
            check=False,
        )
        if res.returncode != 0:
            return None
        lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
        return lines[0] if lines else None

    def print_access_token(self) -> str:
        res = self._exec(
            ["auth", "print-access-token", "--quiet"],
            check=False,
            redact_stdout=True,
        )
        token = res.stdout.strip()
        if res.returncode != 0 or not token:
            detail = res.stderr.strip() or f"exit {res.returncode}"
            raise BenchError(
                f"Could not obtain a fresh GCP OAuth access token: {detail}",
                hint="Run `gcloud auth login` and verify your active account.",
            )
        return token

    def describe_project(self, project_id: str) -> dict[str, Any] | None:
        res = self._exec(
            ["projects", "describe", project_id, "--format=json", "--quiet"],
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def list_enabled_services(self, project_id: str) -> set[str]:
        res = self._exec(
            [
                "services",
                "list",
                "--enabled",
                f"--project={project_id}",
                "--format=value(config.name)",
                "--quiet",
            ]
        )
        return {line.strip() for line in res.stdout.splitlines() if line.strip()}

    def describe_region_quotas(self, project_id: str, region: str) -> dict[str, dict[str, float]]:
        res = self._exec(
            [
                "compute",
                "regions",
                "describe",
                region,
                f"--project={project_id}",
                "--format=json(quotas)",
                "--quiet",
            ]
        )
        payload = json.loads(res.stdout or "{}")
        quotas: dict[str, dict[str, float]] = {}
        for item in payload.get("quotas") or []:
            if not isinstance(item, dict):
                continue
            metric = str(item.get("metric") or "").strip()
            limit = item.get("limit")
            usage = item.get("usage", 0.0)
            if metric and isinstance(limit, (int, float)):
                quotas[metric] = {
                    "limit": float(limit),
                    "usage": float(usage) if isinstance(usage, (int, float)) else 0.0,
                }
        return quotas

    def list_machine_type_zones(
        self, project_id: str, region: str, machine_type: str
    ) -> list[str]:
        res = self._exec(
            [
                "compute",
                "machine-types",
                "list",
                f"--project={project_id}",
                f"--filter=name={machine_type} AND zone:{region}-*",
                "--format=value(zone.basename())",
                "--quiet",
            ]
        )
        zones = {
            line.strip()
            for line in res.stdout.splitlines()
            if _STANDARD_ZONE_RE.match(line.strip()) and line.strip().startswith(f"{region}-")
        }
        return sorted(zones)

    def _list_json(self, args: Sequence[str], action: str) -> list[dict[str, Any]]:
        res = self._exec([*args, "--format=json", "--quiet"])
        return _parse_json_list(res.stdout, action)

    def list_instances(self, project_id: str) -> list[dict[str, Any]]:
        return self._list_json(
            ["compute", "instances", "list", f"--project={project_id}"],
            "compute instances list",
        )

    def list_disks(self, project_id: str) -> list[dict[str, Any]]:
        return self._list_json(
            ["compute", "disks", "list", f"--project={project_id}"],
            "compute disks list",
        )

    def list_networks(self, project_id: str) -> list[dict[str, Any]]:
        return self._list_json(
            ["compute", "networks", "list", f"--project={project_id}"],
            "compute networks list",
        )

    def list_subnetworks(self, project_id: str) -> list[dict[str, Any]]:
        return self._list_json(
            ["compute", "networks", "subnets", "list", f"--project={project_id}"],
            "compute networks subnets list",
        )

    def list_routers(self, project_id: str) -> list[dict[str, Any]]:
        return self._list_json(
            ["compute", "routers", "list", f"--project={project_id}"],
            "compute routers list",
        )

    def list_firewalls(self, project_id: str) -> list[dict[str, Any]]:
        return self._list_json(
            ["compute", "firewall-rules", "list", f"--project={project_id}"],
            "compute firewall-rules list",
        )

    def list_addresses(self, project_id: str) -> list[dict[str, Any]]:
        return self._list_json(
            ["compute", "addresses", "list", f"--project={project_id}"],
            "compute addresses list",
        )

    def list_buckets(self, project_id: str) -> list[dict[str, Any]]:
        return self._list_json(
            ["storage", "buckets", "list", f"--project={project_id}"],
            "storage buckets list",
        )

    def list_service_accounts(self, project_id: str) -> list[dict[str, Any]]:
        return self._list_json(
            ["iam", "service-accounts", "list", f"--project={project_id}"],
            "iam service-accounts list",
        )

    def delete_instance(self, project_id: str, zone: str, name: str) -> None:
        _assert_perfbench_name("instance", name)
        self._exec(
            [
                "compute",
                "instances",
                "delete",
                name,
                f"--project={project_id}",
                f"--zone={zone}",
                "--quiet",
            ]
        )

    def delete_disk(self, project_id: str, zone: str, name: str) -> None:
        _assert_perfbench_name("disk", name)
        self._exec(
            [
                "compute",
                "disks",
                "delete",
                name,
                f"--project={project_id}",
                f"--zone={zone}",
                "--quiet",
            ]
        )

    def delete_router_nat(self, project_id: str, region: str, router: str, name: str) -> None:
        _assert_perfbench_name("router", router)
        _assert_perfbench_name("nat", name)
        self._exec(
            [
                "compute",
                "routers",
                "nats",
                "delete",
                name,
                f"--router={router}",
                f"--region={region}",
                f"--project={project_id}",
                "--quiet",
            ]
        )

    def delete_router(self, project_id: str, region: str, name: str) -> None:
        _assert_perfbench_name("router", name)
        self._exec(
            [
                "compute",
                "routers",
                "delete",
                name,
                f"--region={region}",
                f"--project={project_id}",
                "--quiet",
            ]
        )

    def delete_firewall(self, project_id: str, name: str) -> None:
        _assert_perfbench_name("firewall", name)
        self._exec(["compute", "firewall-rules", "delete", name, f"--project={project_id}", "--quiet"])

    def delete_subnetwork(self, project_id: str, region: str, name: str) -> None:
        _assert_perfbench_name("subnetwork", name)
        self._exec(
            [
                "compute",
                "networks",
                "subnets",
                "delete",
                name,
                f"--region={region}",
                f"--project={project_id}",
                "--quiet",
            ]
        )

    def delete_network(self, project_id: str, name: str) -> None:
        _assert_perfbench_name("network", name)
        self._exec(["compute", "networks", "delete", name, f"--project={project_id}", "--quiet"])

    def delete_address(self, project_id: str, region: str, name: str) -> None:
        _assert_perfbench_name("address", name)
        self._exec(
            [
                "compute",
                "addresses",
                "delete",
                name,
                f"--region={region}",
                f"--project={project_id}",
                "--quiet",
            ]
        )

    def delete_bucket(self, project_id: str, name: str) -> None:
        _assert_perfbench_name("bucket", name)
        self._exec(
            ["storage", "rm", "--recursive", f"gs://{name}", f"--project={project_id}", "--quiet"],
            timeout_s=300.0,
        )

    def delete_service_account(self, project_id: str, email: str) -> None:
        _assert_perfbench_sa(email)
        self._exec(
            ["iam", "service-accounts", "delete", email, f"--project={project_id}", "--quiet"]
        )

    def get_serial_port_output(
        self, project_id: str, zone: str, name: str, *, port: int = 1
    ) -> str:
        res = self._exec(
            [
                "compute",
                "instances",
                "get-serial-port-output",
                name,
                f"--project={project_id}",
                f"--zone={zone}",
                f"--port={port}",
                "--quiet",
            ],
            check=False,
        )
        return res.stdout if res.returncode == 0 else ""
