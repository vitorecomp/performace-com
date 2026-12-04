"""GCP preflight checks (auth, project, APIs, quotas, zone availability)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from helpers.common.errors import BenchError
from helpers.runner.gcp.client import CloudClient

REQUIRED_APIS: tuple[str, ...] = (
    "compute.googleapis.com",
    "storage.googleapis.com",
    "iam.googleapis.com",
)

_MACHINE_VCPU_RE = re.compile(r"-(\d+)(?:-[a-z0-9]+)?$")


@dataclass(frozen=True)
class PreflightReport:
    """Verified cloud readiness and candidate zones for a run."""

    account: str
    project_id: str
    region: str
    zones: tuple[str, ...]
    required_vcpus: int
    warnings: tuple[str, ...] = ()


def estimate_vcpus(machine_type: str) -> int | None:
    """Extract vCPU count from a standard GCE machine type name (e.g. c4-standard-16 -> 16)."""
    match = _MACHINE_VCPU_RE.search(machine_type.strip())
    if not match:
        return None
    count = int(match.group(1))
    return count if count > 0 else None


def run_preflight(
    client: CloudClient,
    *,
    project_id: str,
    region: str,
    host_machine_types: Mapping[str, str],
    requested_zones: Sequence[str] = (),
    provisioning: str = "spot",
) -> PreflightReport:
    """Verify local tools, gcloud auth, project, APIs, regional quotas, and zones.

    Per contract 14.5: a zero ``PREEMPTIBLE_CPUS`` quota MUST NOT be treated as
    a blocker when ``CPUS`` is sufficient (proven in live GCP Spot runs).
    """
    missing_tools = [t for t in ("gcloud", "terraform") if not client.which(t)]
    if missing_tools:
        raise BenchError(
            f"Missing required CLI tool(s): {', '.join(missing_tools)}.",
            hint="Install Google Cloud CLI (`gcloud`) and Terraform (>= 1.5) on PATH.",
        )

    if not project_id or not project_id.strip():
        raise BenchError(
            "No GCP project configured.",
            hint="Pass --project <id> or set GCP_PROJECT in your environment or .env.",
        )
    project_id = project_id.strip()

    account = client.active_account()
    if not account:
        raise BenchError(
            "No active gcloud account found.",
            hint="Run `gcloud auth login` first.",
        )

    project_info = client.describe_project(project_id)
    if project_info is None:
        raise BenchError(
            f"GCP project {project_id!r} was not found or is not accessible by {account}.",
            hint="Verify the project ID and that your account has access.",
        )
    lifecycle = str(project_info.get("lifecycleState") or "ACTIVE")
    if lifecycle != "ACTIVE":
        raise BenchError(
            f"GCP project {project_id!r} is not ACTIVE (state: {lifecycle}).",
            hint="Select an active GCP project with billing enabled.",
        )

    enabled_apis = client.list_enabled_services(project_id)
    missing_apis = [api for api in REQUIRED_APIS if api not in enabled_apis]
    if missing_apis:
        raise BenchError(
            f"Required GCP API(s) not enabled in {project_id}: {', '.join(missing_apis)}.",
            hint=f"Run: gcloud services enable {' '.join(missing_apis)} --project={project_id}",
        )

    # Prove Application Default Credentials against the plain Compute and Storage
    # REST endpoints BEFORE confirmation so 401/ADC errors stop before creation.
    client.verify_adc_endpoints(project_id, region)

    warnings: list[str] = []
    vcpu_counts = [estimate_vcpus(mt) for mt in host_machine_types.values()]
    required_vcpus = sum(c for c in vcpu_counts if c is not None)

    quotas = client.describe_region_quotas(project_id, region)
    cpus_q = quotas.get("CPUS")
    if cpus_q is not None and required_vcpus > 0:
        avail_cpus = cpus_q["limit"] - cpus_q["usage"]
        if avail_cpus < required_vcpus:
            raise BenchError(
                f"Insufficient regional CPUS quota in {region}: need {required_vcpus} vCPUs, "
                f"available {avail_cpus:g} (limit {cpus_q['limit']:g}, usage {cpus_q['usage']:g}).",
                hint="Choose another region (--region) or request a CPUS quota increase.",
            )

    # Contract 14.5: never treat PREEMPTIBLE_CPUS == 0 as a blocker!
    preempt_q = quotas.get("PREEMPTIBLE_CPUS")
    if provisioning == "spot" and preempt_q is not None and preempt_q["limit"] == 0:
        warnings.append(
            f"Regional PREEMPTIBLE_CPUS quota is 0 in {region}; continuing because Spot "
            "instances draw from CPUS quota when PREEMPTIBLE_CPUS is 0."
        )

    for metric, needed in (("NETWORKS", 1), ("ROUTERS", 1)):
        q = quotas.get(metric)
        if q is not None and (q["limit"] - q["usage"]) < needed:
            raise BenchError(
                f"Insufficient regional {metric} quota in {region}: "
                f"available {q['limit'] - q['usage']:g} (limit {q['limit']:g}, usage {q['usage']:g}).",
                hint="Run `./bench sweep` to clean up leftovers or choose another region.",
            )

    if requested_zones:
        cleaned_zones: list[str] = []
        for raw_z in requested_zones:
            z = raw_z.strip()
            if not z:
                continue
            if not z.startswith(f"{region}-"):
                raise BenchError(
                    f"Requested zone {z!r} does not belong to region {region!r}.",
                    hint=f"Pass zones inside {region} (for example {region}-a,{region}-b).",
                )
            if z not in cleaned_zones:
                cleaned_zones.append(z)
        if not cleaned_zones:
            raise BenchError(
                "Requested --zones list is empty.",
                hint=f"Omit --zones to auto-discover zones in {region}.",
            )
        zones = tuple(cleaned_zones)
    else:
        unique_mts = sorted(set(host_machine_types.values()))
        per_mt: dict[str, set[str]] = {}
        for mt in unique_mts:
            mt_zones = set(client.list_machine_type_zones(project_id, region, mt))
            per_mt[mt] = mt_zones
        common: set[str] | None = None
        for mt_zones in per_mt.values():
            common = mt_zones if common is None else (common & mt_zones)
        resolved = sorted(common or set())
        if not resolved:
            detail = ", ".join(
                f"{mt}: {sorted(zs) or ['none']}" for mt, zs in sorted(per_mt.items())
            )
            raise BenchError(
                f"No zone in {region} offers all required machine types ({detail}).",
                hint="Try another --region or adjust machine types in benchmark.yaml.",
            )
        zones = tuple(resolved)

    return PreflightReport(
        account=account,
        project_id=project_id,
        region=region,
        zones=zones,
        required_vcpus=required_vcpus,
        warnings=tuple(warnings),
    )
