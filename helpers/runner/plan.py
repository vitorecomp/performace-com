"""Offline execution plan builder and formatter."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from helpers.common.ids import run_id as make_run_id
from helpers.common.jsonio import read_json
from helpers.runner.manifest import (
    load_benchmark_manifest,
    load_scenarios_manifest,
    resolve_job,
    scenario_unit_duration_s,
)
from helpers.runner.schema_utils import find_latest_pricing, lookup_hourly_price


def build_plan(
    repo_root: Path,
    slug: str,
    *,
    trials: int = 1,
    profile: str = "full",
    on_demand: bool = False,
    region: str = "us-central1",
) -> dict[str, Any]:
    """Build an offline execution plan with units, duration, and pricing estimate."""
    bench_dir = repo_root / "benchmarks" / slug
    bm = load_benchmark_manifest(bench_dir / "benchmark.yaml")
    sm = load_scenarios_manifest(bench_dir / "workload" / "scenarios.yaml", benchmark_dir=bench_dir)
    job = resolve_job(
        bm,
        sm,
        run_id=make_run_id("0000000"),
        provider="gcp",
        profile=profile,
        trials=trials,
        repo_root=repo_root,
        allow_missing_images=True,
    )

    scen_dur = {s["name"]: scenario_unit_duration_s(s) for s in job["scenarios"]}
    unit_rows = [
        {
            "index": idx,
            "unit_id": u["unit_id"],
            "trial": u["trial"],
            "scenario": u["scenario"],
            "candidate": u["candidate"],
            "duration_s": scen_dur[u["scenario"]],
        }
        for idx, u in enumerate(job["units"], start=1)
    ]
    total_load_s = sum(u["duration_s"] for u in unit_rows)
    provisioning = "on_demand" if on_demand else "spot"

    pricing_path = find_latest_pricing(repo_root)
    pricing_snapshot = (
        pricing_path.relative_to(repo_root).as_posix() if pricing_path is not None else None
    )
    pricing_data = read_json(pricing_path) if pricing_path is not None else None

    hourly_by_role: dict[str, float | None] = {}
    for role, host_info in bm.topology["hosts"].items():
        hourly_by_role[role] = (
            lookup_hourly_price(pricing_data, host_info["machine_type"], provisioning, region)
            if pricing_data is not None
            else None
        )

    total_hourly: float | None = None
    est_cost_usd: float | None = None
    if hourly_by_role and all(v is not None for v in hourly_by_role.values()):
        total_hourly = round(sum(float(v) for v in hourly_by_role.values() if v is not None), 6)
        est_cost_usd = round(total_hourly * (total_load_s / 3600.0), 4)

    return {
        "slug": bm.slug,
        "title": bm.title,
        "profile": profile,
        "trials": trials,
        "provisioning": provisioning,
        "region": region,
        "topology": bm.topology,
        "units": unit_rows,
        "estimated_load_duration_s": round(total_load_s, 2),
        "pricing": {
            "snapshot": pricing_snapshot,
            "basis": "compute list price, disks and network not included",
            "hourly_usd_by_role": hourly_by_role,
            "total_hourly_usd": total_hourly,
            "estimated_cost_usd": est_cost_usd,
        },
    }


def format_plan(plan: dict[str, Any]) -> str:
    """Format a human-readable execution plan summary."""
    lines = [
        f"Benchmark: {plan['slug']} — {plan['title']}",
        f"Profile: {plan['profile']} | Trials: {plan['trials']} | Provisioning: {plan['provisioning']} | Region: {plan['region']}",
        "Topology: "
        + plan["topology"]["kind"]
        + " ("
        + ", ".join(f"{r}={h['machine_type']}" for r, h in plan["topology"]["hosts"].items())
        + ")",
        f"Units ({len(plan['units'])}, execution order):",
    ]
    for u in plan["units"]:
        lines.append(
            f"  {u['index']:>2}. {u['unit_id']}  (trial {u['trial']}, {u['scenario']}, {u['candidate']}, ~{u['duration_s']:.1f}s)"
        )
    lines.append(
        f"Estimated measured+cooldown duration: {plan['estimated_load_duration_s']:.1f}s "
        f"({plan['estimated_load_duration_s'] / 60.0:.1f} min, excluding VM boot/build)"
    )
    pricing = plan["pricing"]
    if pricing["estimated_cost_usd"] is not None:
        lines.append(
            f"Estimated compute cost: ${pricing['estimated_cost_usd']:.4f} USD "
            f"(${pricing['total_hourly_usd']:.4f}/hr; snapshot: {pricing['snapshot']}; {pricing['basis']})"
        )
    else:
        snap_note = pricing["snapshot"] or "none found"
        lines.append(
            f"Estimated compute cost: unavailable (pricing snapshot: {snap_note}; {pricing['basis']})"
        )
    return "\n".join(lines)
