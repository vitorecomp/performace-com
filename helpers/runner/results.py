"""Multi-trial normalization, verdicts, pricing enrichment, and result registration."""

from __future__ import annotations

import importlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from helpers.common.errors import BenchError
from helpers.common.jsonio import atomic_write_text, read_json, write_json
from helpers.runner.collect import CollectedRun, collect_from_bus
from helpers.runner.schema_utils import find_latest_pricing, lookup_hourly_price

__all__ = [
    "CollectedRun",
    "build_run",
    "collect_from_bus",
    "finalize_run_outputs",
    "pricing_from_snapshot",
    "register",
    "render_run_reports_to_dir",
]

_SCALAR_KPI_KEYS = (
    "peak_rps",
    "max_rps_within_slo",
    "error_rate",
    "requests_total",
    "errors_total",
    "cpu_pct_at_slo",
    "cpu_pct_at_peak",
    "cpu_pct_max",
    "mem_mb_idle",
    "mem_mb_at_slo",
    "mem_mb_max",
    "rps_per_vcpu",
    "startup_ms",
)


def _lower_median(values: Sequence[float | int | None]) -> float | None:
    nums = sorted(float(v) for v in values if v is not None)
    if not nums:
        return None
    return nums[(len(nums) - 1) // 2]


def _lower_median_with_missing(values: Sequence[float | int | None]) -> float | None:
    if not values:
        return None
    ordered = sorted(values, key=lambda v: (-1, 0.0) if v is None else (1, float(v)))
    pick = ordered[(len(ordered) - 1) // 2]
    return float(pick) if pick is not None else None


def _spread_stats(values: Sequence[float | int | None]) -> dict[str, float | None]:
    if not values:
        return {"min": None, "max": None}
    nums = [float(v) for v in values if v is not None]
    if not nums:
        return {"min": None, "max": None}
    min_val = None if any(v is None for v in values) else min(nums)
    return {"min": min_val, "max": max(nums)}


def _usd_per_million(rps: float | None, hourly_usd: float | None) -> float | None:
    if rps is None or hourly_usd is None or rps <= 0:
        return None
    return round((hourly_usd / (rps * 3600.0)) * 1_000_000.0, 6)


def _round_value(val: Any, digits: int = 3) -> Any:
    if isinstance(val, bool):
        return val
    if isinstance(val, float):
        return round(val, digits)
    if isinstance(val, list):
        return [_round_value(x, digits) for x in val]
    if isinstance(val, dict):
        return {k: _round_value(v, digits) for k, v in val.items()}
    return val


def _pick_median_trial_unit(cand_units: Sequence[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(
        cand_units,
        key=lambda u: (
            (-1, 0.0, int(u["trial"]))
            if u.get("kpis", {}).get("max_rps_within_slo") is None
            else (1, float(u["kpis"]["max_rps_within_slo"]), int(u["trial"]))
        ),
    )
    return ordered[(len(ordered) - 1) // 2]


def _compute_verdict(cand_results: Sequence[dict[str, Any]], trials_count: int) -> dict[str, Any]:
    trial_note = "1 trial measures no run-to-run variation" if trials_count == 1 else f"{trials_count} trials"

    def _inconclusive(note: str, margin_pct: float = 0.0) -> dict[str, Any]:
        return {
            "metric": "max_rps_within_slo",
            "leader": None,
            "margin_pct": margin_pct,
            "conclusive": False,
            "note": note,
        }

    if len(cand_results) < 2:
        return _inconclusive(f"Need at least two candidates to rank ({trial_note}).")

    invalid = [r["candidate"] for r in cand_results if not r["validity"].get("ok")]
    if invalid:
        return _inconclusive(f"Inconclusive: invalid result for {', '.join(invalid)} ({trial_note}).")

    unsat = [r["candidate"] for r in cand_results if not r["validity"].get("saturated")]
    if unsat:
        return _inconclusive(
            f"Inconclusive: {', '.join(unsat)} did not reach saturation, so throughput is a "
            f"lower bound only ({trial_note})."
        )

    missing = [
        r["candidate"]
        for r in cand_results
        if r["kpis"].get("max_rps_within_slo") is None
        or any(t["kpis"].get("max_rps_within_slo") is None for t in r.get("trials", []))
    ]
    if missing:
        return _inconclusive(
            f"Inconclusive: {', '.join(missing)} failed to meet the SLO in one or more trials ({trial_note})."
        )

    ranked = sorted(cand_results, key=lambda r: float(r["kpis"]["max_rps_within_slo"]), reverse=True)
    top, runner = ranked[0], ranked[1]
    top_v = float(top["kpis"]["max_rps_within_slo"])
    run_v = float(runner["kpis"]["max_rps_within_slo"])
    if run_v <= 0:
        return _inconclusive(f"Inconclusive: runner-up throughput is zero ({trial_note}).")

    margin_pct = round(((top_v - run_v) / run_v) * 100.0, 2)
    if trials_count >= 3:
        top_min = float(top["spread"]["max_rps_within_slo"]["min"])
        other_max = max(float(r["spread"]["max_rps_within_slo"]["max"]) for r in ranked[1:])
        if top_min > other_max:
            return {
                "metric": "max_rps_within_slo",
                "leader": top["candidate"],
                "margin_pct": margin_pct,
                "conclusive": True,
                "note": (
                    f"{top['candidate']} leads {runner['candidate']} by {margin_pct:.1f}% "
                    f"(non-overlapping min/max across {trials_count} trials)."
                ),
            }
        return _inconclusive(
            f"Inconclusive: trial ranges overlap between {top['candidate']} and "
            f"{runner['candidate']} across {trials_count} trials (median margin {margin_pct:.1f}%).",
            margin_pct=margin_pct,
        )

    if margin_pct >= 10.0:
        return {
            "metric": "max_rps_within_slo",
            "leader": top["candidate"],
            "margin_pct": margin_pct,
            "conclusive": True,
            "note": f"{top['candidate']} leads {runner['candidate']} by {margin_pct:.1f}% (>= 10% threshold; {trial_note}).",
        }
    return _inconclusive(
        f"Inconclusive: {margin_pct:.1f}% margin is below the 10% threshold ({trial_note}).",
        margin_pct=margin_pct,
    )


def pricing_from_snapshot(
    repo_root: Path,
    job: Mapping[str, Any],
    *,
    region: str = "us-central1",
    provisioning: str = "spot",
    duration_s: float = 0.0,
) -> dict[str, Any]:
    """Build run-level pricing metadata from the newest gcp-*.json snapshot."""
    snap_path = find_latest_pricing(repo_root)
    if snap_path is None:
        return {
            "snapshot": None,
            "currency": "USD",
            "region": region,
            "sut_usd_per_hour": {"on_demand": None, "spot": None},
            "run_cost_estimate_usd": None,
            "basis": "compute list price, disks and network not included",
        }
    pdata = read_json(snap_path)
    hosts = job.get("topology", {}).get("hosts", {})
    sut_mt = str(hosts.get("sut", {}).get("machine_type", ""))
    sut_od = lookup_hourly_price(pdata, sut_mt, "on_demand", region) if sut_mt else None
    sut_sp = lookup_hourly_price(pdata, sut_mt, "spot", region) if sut_mt else None
    total_hr = 0.0
    all_priced = bool(hosts)
    for hinfo in hosts.values():
        p = lookup_hourly_price(pdata, str(hinfo["machine_type"]), provisioning, region)
        if p is None:
            all_priced = False
            break
        total_hr += p
    est_usd = round(total_hr * (duration_s / 3600.0), 4) if all_priced and duration_s > 0 else None
    return {
        "snapshot": snap_path.relative_to(repo_root).as_posix(),
        "currency": "USD",
        "region": region,
        "sut_usd_per_hour": {"on_demand": sut_od, "spot": sut_sp},
        "run_cost_estimate_usd": est_usd,
        "basis": "compute list price, disks and network not included",
    }


def _aggregate_candidate(
    cname: str,
    c_units: Sequence[dict[str, Any]],
    od_rate: float | None,
    sp_rate: float | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    trial_entries: list[dict[str, Any]] = []
    for u in c_units:
        ukpis = dict(u["kpis"])
        max_slo = ukpis.get("max_rps_within_slo")
        ukpis["usd_per_million_requests"] = _usd_per_million(max_slo, od_rate)
        ukpis["usd_per_million_requests_spot"] = _usd_per_million(max_slo, sp_rate)
        u["kpis"] = ukpis
        trial_entries.append({"trial": int(u["trial"]), "kpis": ukpis, "validity": dict(u["validity"])})

    med_unit = _pick_median_trial_unit(c_units)
    agg_kpis: dict[str, Any] = {
        k: (
            _lower_median_with_missing([u["kpis"].get(k) for u in c_units])
            if k == "max_rps_within_slo"
            else _lower_median([u["kpis"].get(k) for u in c_units])
        )
        for k in _SCALAR_KPI_KEYS
    }
    agg_kpis["peak_stage"] = med_unit["kpis"].get("peak_stage")
    agg_kpis["slo_stage"] = med_unit["kpis"].get("slo_stage")
    lat_slo = med_unit["kpis"].get("latency_ms_at_slo")
    lat_peak = med_unit["kpis"].get("latency_ms_at_peak")
    agg_kpis["latency_ms_at_slo"] = dict(lat_slo) if isinstance(lat_slo, Mapping) else None
    agg_kpis["latency_ms_at_peak"] = dict(lat_peak) if isinstance(lat_peak, Mapping) else None
    agg_kpis["usd_per_million_requests"] = _usd_per_million(agg_kpis.get("max_rps_within_slo"), od_rate)
    agg_kpis["usd_per_million_requests_spot"] = _usd_per_million(agg_kpis.get("max_rps_within_slo"), sp_rate)

    spread = {
        "max_rps_within_slo": _spread_stats([u["kpis"].get("max_rps_within_slo") for u in c_units]),
        "peak_rps": _spread_stats([u["kpis"].get("peak_rps") for u in c_units]),
    }
    c_warnings = sorted({str(w) for u in c_units for w in u["validity"].get("warnings", [])})
    c_ok = all(bool(u["validity"].get("ok")) for u in c_units)
    c_sat = all(bool(u["validity"].get("saturated")) for u in c_units)
    lg_vals = [float(u["validity"]["loadgen_cpu_pct_max"]) for u in c_units if u["validity"].get("loadgen_cpu_pct_max") is not None]
    med_val = med_unit["validity"]
    cand_validity = {
        "ok": c_ok,
        "warnings": c_warnings,
        "saturated": c_sat,
        "loadgen_cpu_pct_max": max(lg_vals) if lg_vals else 0.0,
        "throttled_s": med_val.get("throttled_s"),
        "telemetry_complete": all(bool(u["validity"].get("telemetry_complete")) for u in c_units),
        "conformance_passed": all(bool(u["validity"].get("conformance_passed")) for u in c_units),
        "sut_restarts": sum(int(u["validity"].get("sut_restarts") or 0) for u in c_units),
        "oom_killed": any(bool(u["validity"].get("oom_killed")) for u in c_units),
    }
    result = {
        "candidate": cname,
        "kpis": agg_kpis,
        "spread": spread,
        "trials": trial_entries,
        "stages": list(med_unit["stages"]),
        "validity": cand_validity,
        "response_sample": med_unit.get("response_sample"),
    }
    return result, med_unit


def build_run(
    job: Mapping[str, Any],
    units: Sequence[dict[str, Any]],
    hosts: Mapping[str, Any],
    trials: Sequence[dict[str, Any]],
    pricing: Mapping[str, Any] | None,
    *,
    environment: Mapping[str, Any] | None = None,
    candidate_build: Mapping[str, Mapping[str, Any]] | None = None,
    started_at: str = "",
    finished_at: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Aggregate normalized unit outputs into run summary.json and timeseries.json."""
    trials_count = int(job["trials"])
    pricing_dict = dict(pricing) if pricing is not None else {
        "snapshot": None,
        "currency": "USD",
        "region": str((environment or {}).get("region") or "us-central1"),
        "sut_usd_per_hour": {"on_demand": None, "spot": None},
        "run_cost_estimate_usd": None,
        "basis": "compute list price, disks and network not included",
    }
    sut_rates = pricing_dict.get("sut_usd_per_hour") or {}
    od_rate = float(sut_rates["on_demand"]) if sut_rates.get("on_demand") is not None else None
    sp_rate = float(sut_rates["spot"]) if sut_rates.get("spot") is not None else None

    by_sc: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for unit in units:
        by_sc.setdefault((str(unit["scenario"]), str(unit["candidate"])), []).append(unit)

    cands_build = candidate_build or {}
    candidates_summary = [
        {
            "name": str(c["name"]),
            "display_name": c["display_name"],
            "language": c["language"],
            "language_version": c["language_version"],
            "framework": c["framework"],
            "framework_version": c["framework_version"],
            "color": c.get("color"),
            "tuning": dict(c.get("tuning") or {}),
            "image_size_bytes": cands_build.get(str(c["name"]), {}).get("image_size_bytes"),
            "build_seconds": cands_build.get(str(c["name"]), {}).get("build_seconds"),
        }
        for c in job["candidates"]
    ]

    scenarios_out: list[dict[str, Any]] = []
    ts_series: list[dict[str, Any]] = []
    all_run_warnings: set[str] = set()
    all_run_ok = True

    for scen in job["scenarios"]:
        sname = str(scen["name"])
        cand_results: list[dict[str, Any]] = []
        for cand in job["candidates"]:
            cname = str(cand["name"])
            c_units = sorted(by_sc.get((sname, cname), []), key=lambda u: int(u["trial"]))
            if not c_units:
                raise BenchError(f"Missing collected units for scenario={sname!r}, candidate={cname!r}")
            res, med_unit = _aggregate_candidate(cname, c_units, od_rate, sp_rate)
            cand_results.append(res)
            all_run_warnings.update(res["validity"]["warnings"])
            all_run_ok = all_run_ok and res["validity"]["ok"]

            ordered_for_ts = [med_unit] + [u for u in c_units if u["trial"] != med_unit["trial"]]
            for u in ordered_for_ts:
                entry = {"scenario": sname, "candidate": cname, "trial": int(u["trial"]), "interval_s": scen["interval_s"]}
                entry.update(_round_value(u["series"], 3))
                ts_series.append(entry)

        scenarios_out.append(
            {
                "name": sname,
                "title": scen["title"],
                "description": scen["description"],
                "load": {"driver": scen["driver"], "think_time_ms": scen["think_time_ms"], "slo": scen["slo"]},
                "results": cand_results,
                "verdict": _compute_verdict(cand_results, trials_count),
            }
        )

    env_in = dict(environment or {})
    summary = {
        "schema_version": 1,
        "run_id": job["run_id"],
        "profile": job["profile"],
        "benchmark": dict(job["benchmark"]),
        "started_at": started_at,
        "finished_at": finished_at,
        "git": dict(job["git"]),
        "environment": {
            "provider": str(env_in.get("provider") or job["provider"]),
            "region": str(env_in.get("region") or pricing_dict.get("region") or "local"),
            "zone": str(env_in.get("zone") or "local"),
            "provisioning": str(env_in.get("provisioning") or job["provider"]),
            "preemptions": int(env_in.get("preemptions", 0)),
            "epochs": int(env_in.get("epochs", 1)),
            "hosts": dict(hosts),
            "trials": list(trials),
        },
        "pricing": pricing_dict,
        "config": {"trials": trials_count, "sut_resources": dict(job["sut"]["resources"]), "single_trial_margin_pct": 10},
        "candidates": candidates_summary,
        "parity": list(job["parity"]),
        "scenarios": scenarios_out,
        "validity": {"ok": all_run_ok, "warnings": sorted(all_run_warnings)},
    }
    timeseries = {
        "schema_version": 1,
        "run_id": job["run_id"],
        "benchmark": job["benchmark"]["slug"],
        "series": ts_series,
    }
    return summary, timeseries


def render_run_reports_to_dir(
    out_dir: Path,
    summary: Mapping[str, Any],
    timeseries: Mapping[str, Any],
) -> None:
    """Render report.md and charts/*.svg into out_dir (for local runs under .bench_work/)."""
    try:
        charts_mod = importlib.import_module("helpers.reporting.charts_svg")
        md_mod = importlib.import_module("helpers.reporting.markdown")
    except ImportError as exc:
        raise BenchError("helpers.reporting is required to render run reports.") from exc
    atomic_write_text(out_dir / "report.md", md_mod.render_run_report(summary))
    charts_dir = out_dir / "charts"
    for scen in summary.get("scenarios", []):
        if not isinstance(scen, Mapping):
            continue
        svgs = charts_mod.render_scenario_charts(summary, timeseries, scen)
        for fname, svg_text in sorted(svgs.items()):
            atomic_write_text(charts_dir / fname, svg_text)


def finalize_run_outputs(
    repo_root: Path,
    job: Mapping[str, Any],
    collected: CollectedRun,
    work_dir: Path,
    *,
    environment: Mapping[str, Any],
    estimated_cost_usd: float | None = None,
    started_at: str = "",
    finished_at: str = "",
    render_reports: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], Path]:
    """Build summary/timeseries, write to work_dir/out/, and optionally render report/charts."""
    pricing = pricing_from_snapshot(
        repo_root,
        job,
        region=str(environment.get("region") or "us-central1"),
        provisioning=str(environment.get("provisioning") or job["provider"]),
    )
    if estimated_cost_usd is not None:
        pricing["run_cost_estimate_usd"] = estimated_cost_usd
    summary, timeseries = build_run(
        job,
        collected.units,
        collected.hosts,
        collected.trials,
        pricing,
        environment=environment,
        candidate_build=collected.candidate_build,
        started_at=started_at,
        finished_at=finished_at,
    )
    out_dir = work_dir / "out"
    write_json(out_dir / "summary.json", summary, indent=2, sort_keys=False)
    write_json(out_dir / "timeseries.json", timeseries, compact=True, sort_keys=False)
    if render_reports:
        render_run_reports_to_dir(out_dir, summary, timeseries)
    return summary, timeseries, out_dir


def register(
    repo_root: Path,
    job: Mapping[str, Any],
    summary: Mapping[str, Any],
    timeseries: Mapping[str, Any],
    *,
    refresh_reports: bool = True,
) -> Path:
    """Register a clean full GCP run into benchmarks/<slug>/results/<run_id>/."""
    if job.get("provider") != "gcp" or summary.get("environment", {}).get("provider") != "gcp":
        raise BenchError(
            "Refusing to register non-GCP run.",
            hint="Only gcp + full + clean git runs may be registered; local runs stay in .bench_work/.",
        )
    if job.get("profile") != "full" or summary.get("profile") != "full":
        raise BenchError(
            "Refusing to register non-full profile run.",
            hint="Re-run with --profile full to register results.",
        )
    if job.get("git", {}).get("dirty") or summary.get("git", {}).get("dirty"):
        raise BenchError(
            "Refusing to register run from a dirty git working tree.",
            hint="Commit or stash changes and run without --allow-dirty to register.",
        )

    slug = str(job["benchmark"]["slug"])
    run_id = str(job["run_id"])
    run_dir = repo_root / "benchmarks" / slug / "results" / run_id
    if run_dir.exists():
        raise BenchError(
            f"Refusing to overwrite existing registered run: {run_dir}",
            hint="Registered summary.json and timeseries.json are immutable.",
        )

    write_json(run_dir / "summary.json", summary, indent=2, sort_keys=False)
    write_json(run_dir / "timeseries.json", timeseries, compact=True, sort_keys=False)

    if refresh_reports:
        try:
            derive_mod = importlib.import_module("helpers.reporting.derive")
            derive_mod.refresh(repo_root, check=False, slug=slug, run_id=run_id)
        except ImportError as exc:
            raise BenchError("helpers.reporting.derive is required to update derived reports/index.") from exc

    return run_dir
