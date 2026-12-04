"""Supervision loop: heartbeats, machine liveness, preemption epochs, budget, timeout."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from helpers.common.errors import BenchError
from helpers.runner.gcp.client import CloudClient
from helpers.runner.gcp.pricing import PricingSnapshot

DEFAULT_POLL_S = 10.0
DEFAULT_HEARTBEAT_TIMEOUT_S = 300.0  # 5 minutes per contract 14.2
DEFAULT_BUDGET_USD = 5.0

TERMINATED_STATUSES = frozenset({"TERMINATED", "STOPPED", "STOPPING", "SUSPENDED", "SUSPENDING"})


class BudgetExceededError(BenchError):
    """Raised when estimated cloud spend reaches --budget-usd."""

    def __init__(
        self,
        message: str,
        hint: str | None = None,
        *,
        estimated_spend_usd: float | None = None,
    ) -> None:
        super().__init__(message, hint=hint)
        self.estimated_spend_usd = estimated_spend_usd


class RunTimeoutError(BenchError):
    """Raised when elapsed wall time exceeds limits.run_timeout_s."""


@dataclass(frozen=True)
class EpochInfo:
    """State of the currently active provisioning epoch."""

    epoch: int
    zone: str
    instance_names: dict[str, str]  # role -> GCE instance name
    machine_types: dict[str, str]  # role -> GCE machine type
    provisioning: str
    started_monotonic: float


@dataclass(frozen=True)
class SuperviseResult:
    """Summary returned when the benchmark finishes on the bus."""

    epochs: int
    preemptions: int
    final_zone: str
    estimated_spend_usd: float | None
    elapsed_s: float
    complete_payload: dict[str, Any]


def parse_heartbeat_ts(raw_ts: Any) -> float | None:
    """Parse heartbeat timestamp as Unix epoch seconds (ISO-8601 UTC or numeric)."""
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        return float(raw_ts)
    if isinstance(raw_ts, str):
        text = raw_ts.strip()
        if not text:
            return None
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            try:
                return float(text)
            except ValueError:
                return None
    return None


def compute_hourly_burn_rate(
    snapshot: PricingSnapshot | None,
    *,
    region: str,
    machine_types: Mapping[str, str],
    provisioning: str,
) -> float | None:
    """Sum hourly USD list prices across all active hosts, or None if any price is missing."""
    if snapshot is None:
        return None
    total = 0.0
    for mt in machine_types.values():
        rate = snapshot.hourly_rate(region, mt, provisioning)
        if rate is None:
            return None
        total += rate
    return total


def _check_vm_liveness(
    client: CloudClient,
    project_id: str,
    epoch_info: EpochInfo,
) -> str | None:
    """Return a failure reason string if any expected instance is missing or terminated."""
    instances = client.list_instances(project_id)
    by_name = {str(inst.get("name") or ""): inst for inst in instances}
    for role, expected_name in sorted(epoch_info.instance_names.items()):
        inst = by_name.get(expected_name)
        if inst is None:
            return f"instance {expected_name} ({role}) is missing (preempted or deleted)"
        status = str(inst.get("status") or "UNKNOWN").upper()
        if status in TERMINATED_STATUSES:
            return f"instance {expected_name} ({role}) status is {status}"
    return None


def _check_heartbeats(
    bus: Any,
    epoch_info: EpochInfo,
    *,
    now_wall: float,
    now_mono: float,
    heartbeat_timeout_s: float,
) -> str | None:
    """Return a failure reason if any role's heartbeat is missing past grace or stale."""
    epoch_age = now_mono - epoch_info.started_monotonic
    for role in sorted(epoch_info.instance_names):
        hb = bus.get_json(f"heartbeat/{role}.json")
        if not isinstance(hb, Mapping):
            if epoch_age >= heartbeat_timeout_s:
                return (
                    f"no heartbeat from {role} after {int(epoch_age)}s "
                    f"(limit {int(heartbeat_timeout_s)}s)"
                )
            continue
        hb_epoch = hb.get("epoch")
        if hb_epoch is not None and int(hb_epoch) < epoch_info.epoch:
            if epoch_age >= heartbeat_timeout_s:
                return (
                    f"heartbeat for {role} is still on old epoch {hb_epoch} "
                    f"after {int(epoch_age)}s (expected epoch {epoch_info.epoch})"
                )
            continue
        ts = parse_heartbeat_ts(hb.get("ts"))
        if ts is None:
            if epoch_age >= heartbeat_timeout_s:
                return f"heartbeat for {role} has unparseable timestamp {hb.get('ts')!r}"
            continue
        age_s = now_wall - ts
        if age_s > heartbeat_timeout_s:
            return (
                f"heartbeat for {role} is stale ({int(age_s)}s old, "
                f"limit {int(heartbeat_timeout_s)}s)"
            )
    return None


def supervise_run(
    *,
    client: CloudClient,
    bus: Any,
    project_id: str,
    region: str,
    initial_epoch: EpochInfo,
    replace_hosts: Callable[[int, str], EpochInfo],
    pricing: PricingSnapshot | None,
    run_id: str = "",
    budget_usd: float = DEFAULT_BUDGET_USD,
    run_timeout_s: float = 5400.0,
    poll_s: float = DEFAULT_POLL_S,
    heartbeat_timeout_s: float = DEFAULT_HEARTBEAT_TIMEOUT_S,
    max_preemptions: int = 10,
    clock_fn: Callable[[], float] = time.monotonic,
    wall_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
    emit: Callable[[str], None] | None = None,
) -> SuperviseResult:
    """Supervise a GCP benchmark run until completion, failure, budget stop, or timeout.

    On preemption or stale heartbeat (> 5 min), calls ``replace_hosts(next_epoch,
    prev_zone)``, writes ``control/epoch.json``, increments ``preemptions``, and
    continues supervising (completed trials stay on the bus per contract 7.3).
    """
    run_start = clock_fn()
    current = initial_epoch
    preemptions = 0
    accumulated_spend_usd = 0.0
    has_pricing = (
        compute_hourly_burn_rate(
            pricing,
            region=region,
            machine_types=current.machine_types,
            provisioning=current.provisioning,
        )
        is not None
    )

    def _current_spend(now_m: float) -> float | None:
        if not has_pricing:
            return None
        rate = compute_hourly_burn_rate(
            pricing,
            region=region,
            machine_types=current.machine_types,
            provisioning=current.provisioning,
        )
        if rate is None:
            return None
        epoch_hours = max(0.0, now_m - current.started_monotonic) / 3600.0
        return accumulated_spend_usd + rate * epoch_hours

    while True:
        now_m = clock_fn()
        now_w = wall_fn()
        elapsed_s = now_m - run_start

        complete = bus.get_json("status/complete.json")
        if isinstance(complete, Mapping):
            spend = _current_spend(now_m)
            return SuperviseResult(
                epochs=current.epoch,
                preemptions=preemptions,
                final_zone=current.zone,
                estimated_spend_usd=round(spend, 6) if spend is not None else None,
                elapsed_s=elapsed_s,
                complete_payload=dict(complete),
            )

        failed = bus.get_json("status/failed.json")
        if isinstance(failed, Mapping):
            role = failed.get("role", "unknown")
            phase = failed.get("phase", "unknown")
            err = str(failed.get("error") or "agent reported permanent failure")
            tail = str(failed.get("log_tail") or "").strip()
            detail = f"Host agent {role} failed during {phase}: {err}"
            if tail:
                detail += f"\n--- log tail ---\n{tail}"
            hint = "Inspect agent logs in .bench_work/runs/<run_id>/bus/logs/ or fix the failing candidate/workload."
            err_lower = err.lower()
            if any(tok in err_lower for tok in ("timed out", "timeout", "connect", "unreachable")):
                fw_rule = f"perfbench-{run_id}-loadgen-to-sut" if run_id else "perfbench-<run_id>-loadgen-to-sut"
                hint = (
                    f"Network path between loadgen and SUT may be blocked; check firewall rule "
                    f"{fw_rule} and saved logs under .bench_work/runs/<run_id>/bus/logs/."
                )
            raise BenchError(detail, hint=hint)

        if elapsed_s >= run_timeout_s:
            raise RunTimeoutError(
                f"Run exceeded time limit of {int(run_timeout_s)}s (elapsed {int(elapsed_s)}s).",
                hint="Infrastructure will be destroyed automatically.",
            )

        spend = _current_spend(now_m)
        if spend is not None and budget_usd > 0 and spend >= budget_usd:
            raise BudgetExceededError(
                f"Estimated compute spend (${spend:.4f}) reached budget cap (${budget_usd:.2f}).",
                hint="Stopping and destroying infrastructure. Raise --budget-usd if a longer run is intended.",
                estimated_spend_usd=round(spend, 6),
            )

        loss_reason = _check_vm_liveness(client, project_id, current)
        if loss_reason is None:
            loss_reason = _check_heartbeats(
                bus,
                current,
                now_wall=now_w,
                now_mono=now_m,
                heartbeat_timeout_s=heartbeat_timeout_s,
            )

        if loss_reason is not None:
            # Bank elapsed spend of the lost epoch before replacing hosts.
            if spend is not None:
                accumulated_spend_usd = spend
            preemptions += 1
            if preemptions > max_preemptions:
                raise BenchError(
                    f"Exceeded maximum preemption/recovery count ({max_preemptions}); "
                    f"last cause: {loss_reason}",
                    hint="Retry with --on-demand or choose another region.",
                )
            next_epoch = current.epoch + 1
            if emit is not None:
                emit(
                    f"[supervise] Host loss detected ({loss_reason}); "
                    f"replacing all hosts for epoch {next_epoch}..."
                )
            # Write the next epoch BEFORE provisioning replacement VMs so surviving
            # old-epoch agents stop cleanly and newly booted VMs immediately read
            # epoch == next_epoch instead of racing with the previous epoch.
            bus.put_json(
                "control/epoch.json",
                {
                    "epoch": next_epoch,
                    "reason": "preemption",
                    "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            )
            current = replace_hosts(next_epoch, current.zone)
            continue

        remaining = max(0.0, run_timeout_s - elapsed_s)
        sleep_fn(min(poll_s, remaining))
