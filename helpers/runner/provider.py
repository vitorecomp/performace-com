"""Provider protocol and lifecycle records shared by LocalProvider and GcpProvider."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from helpers.common.bus import Bus


@dataclass(frozen=True)
class HostInstance:
    """Provisioned host metadata tracked across epochs."""

    role: str
    name: str
    instance_id: str
    zone: str = ""
    machine_type: str = ""
    provisioning: str = "local"
    internal_ip: str = ""


@dataclass(frozen=True)
class PreflightRequest:
    """Inputs for provider preflight checks and pricing/zone discovery."""

    repo_root: Path
    run_id: str
    job: dict[str, Any]
    work_dir: Path
    project: str | None = None
    region: str = "us-central1"
    zones: tuple[str, ...] = ()
    provisioning: str = "spot"
    budget_usd: float = 5.0
    verbose: bool = False
    yes: bool = False
    log: logging.Logger | None = None


@dataclass(frozen=True)
class PreflightResult:
    """Outputs of preflight: resolved location, pricing, and zone candidates."""

    ok: bool
    provider: str
    project: str | None = None
    region: str | None = None
    zones: tuple[str, ...] = ()
    provisioning: str = "spot"
    machine_types: dict[str, str] = field(default_factory=dict)
    sut_usd_per_hour: dict[str, float | None] = field(
        default_factory=lambda: {"on_demand": None, "spot": None}
    )
    total_usd_per_hour: float | None = None
    estimated_cost_usd: float | None = None
    pricing_snapshot: str | None = None
    warnings: tuple[str, ...] = ()
    notes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProvisionRequest:
    """Inputs for provisioning infrastructure or local run state."""

    repo_root: Path
    run_id: str
    job: dict[str, Any]
    preflight: PreflightResult
    work_dir: Path
    verbose: bool = False
    log: logging.Logger | None = None


@dataclass(frozen=True)
class ProvisionResult:
    """Outputs of provisioning: bus coordinates, hosts, and initial epoch."""

    run_id: str
    provider: str
    bus_url: str
    token_provider: Callable[[], str] | None = None
    zone: str | None = None
    region: str | None = None
    provisioning: str = "spot"
    epoch: int = 1
    hosts: dict[str, HostInstance] = field(default_factory=dict)
    network_override: dict[str, Any] | None = None
    tf_dir: Path | None = None
    bucket: str | None = None
    started_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SuperviseRequest:
    """Inputs for supervising a provisioned run until completion or failure."""

    repo_root: Path
    run_id: str
    job: dict[str, Any]
    bus: Bus
    preflight: PreflightResult
    provision: ProvisionResult
    work_dir: Path
    budget_usd: float = 5.0
    run_timeout_s: float = 5400.0
    verbose: bool = False
    log: logging.Logger | None = None


@dataclass(frozen=True)
class SuperviseResult:
    """Terminal supervision status, epoch/preemption counts, and host provenance."""

    ok: bool
    status: str
    epochs: int = 1
    preemptions: int = 0
    zone: str | None = None
    hosts: dict[str, HostInstance] = field(default_factory=dict)
    started_at: str = ""
    finished_at: str = ""
    estimated_cost_usd: float | None = None
    error: str | None = None
    hint: str | None = None
    failed_payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class DiagnosticsRequest:
    """Inputs for collecting provider diagnostics before destroy."""

    repo_root: Path
    run_id: str
    work_dir: Path
    bus: Bus | None = None
    project: str | None = None
    region: str | None = None
    zone: str | None = None
    provision: ProvisionResult | None = None
    hosts: dict[str, HostInstance] = field(default_factory=dict)
    log: logging.Logger | None = None


@dataclass(frozen=True)
class DestroyRequest:
    """Inputs for tearing down run resources and auditing leftovers."""

    repo_root: Path
    run_id: str
    work_dir: Path
    project: str | None = None
    region: str | None = None
    zone: str | None = None
    provision: ProvisionResult | None = None
    assume_yes: bool = True
    verbose: bool = False
    log: logging.Logger | None = None


@dataclass(frozen=True)
class LeftoverResource:
    """One platform-owned resource still present after destroy."""

    kind: str
    name: str
    location: str = ""
    detail: str = ""


@dataclass(frozen=True)
class DestroyResult:
    """Outputs of destroy and cleanup audit."""

    ok: bool
    destroyed: tuple[str, ...] = ()
    leftovers: tuple[LeftoverResource, ...] = ()
    error: str | None = None
    hint: str | None = None


class Provider(Protocol):
    """Execution backend contract implemented by LocalProvider and GcpProvider."""

    name: str

    def preflight(self, req: PreflightRequest) -> PreflightResult: ...
    def provision(self, req: ProvisionRequest) -> ProvisionResult: ...
    def supervise(self, req: SuperviseRequest) -> SuperviseResult: ...
    def destroy(self, req: DestroyRequest) -> DestroyResult: ...
