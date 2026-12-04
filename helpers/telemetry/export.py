"""Normalize raw host telemetry and driver output into unit KPIs and time series."""

from __future__ import annotations

from typing import Any

from helpers.telemetry._series import (
    clamp_pct,
    counter_rate_bucket,
    counter_times,
    cpu_bucket_pct,
    gauge_bucket,
    max_non_null,
    mean_non_null,
    prepare_cpu_counters,
    prepare_series,
    unwrap_counter,
)

MB_BYTES = 1_000_000.0
LATENCY_SERIES_KEYS: tuple[str, ...] = ("p50", "p90", "p95", "p99", "p999")


def _extract_conformance_passed(unit_meta: dict[str, Any]) -> bool:
    if "conformance_passed" in unit_meta:
        return bool(unit_meta["conformance_passed"])
    conf = unit_meta.get("conformance")
    if isinstance(conf, bool):
        return conf
    if isinstance(conf, dict):
        if "passed" in conf:
            return bool(conf["passed"])
        if "ok" in conf:
            return bool(conf["ok"])
    if isinstance(conf, list):
        return all(bool(item.get("passed", item.get("ok", False))) for item in conf)
    return True


def _compute_idle_mem_mb(
    unit_meta: dict[str, Any],
    driver_summary: dict[str, Any],
    intervals: list[dict[str, Any]],
    mem_ws_ts: list[float],
    mem_ws_vals: list[float],
) -> float | None:
    if not mem_ws_ts:
        return None
    idle_start = unit_meta.get("idle_started_ts")
    idle_end = unit_meta.get("idle_finished_ts")
    if idle_start is not None and idle_end is not None:
        samples = [
            v
            for t, v in zip(mem_ws_ts, mem_ws_vals)
            if float(idle_start) <= t <= float(idle_end)
        ]
        return (sum(samples) / len(samples)) / MB_BYTES if samples else None

    load_started_ts = driver_summary.get("load_started_ts")
    if load_started_ts is None and intervals:
        load_started_ts = intervals[0].get("ts")
    if load_started_ts is None:
        return None
    samples = [v for t, v in zip(mem_ws_ts, mem_ws_vals) if t < float(load_started_ts)]
    if not samples:
        return None
    return (sum(samples) / len(samples)) / MB_BYTES


def _is_saturated(
    eligible_stages: list[dict[str, Any]],
    slo_stage_obj: dict[str, Any] | None,
) -> bool:
    """Evaluate saturation over non-loadgen-limited stages E per contract section 10."""
    if not eligible_stages:
        return False
    last = eligible_stages[-1]
    if slo_stage_obj is None or int(slo_stage_obj["stage"]) != int(last["stage"]):
        return True
    if any(
        st["sut_cpu_pct"] is not None and st["sut_cpu_pct"] >= 95.0
        for st in eligible_stages
    ):
        return True
    cutoff = 0.8 * last["clients"]
    refs = [st for st in eligible_stages[:-1] if st["clients"] <= cutoff]
    if refs:
        ref = refs[-1]
        if last["rps"] < 1.05 * ref["rps"]:
            return True
    return False


def build_unit(
    unit_meta: dict[str, Any],
    driver_summary: dict[str, Any],
    intervals: list[dict[str, Any]],
    host_raw: dict[str, Any],
    scenario: dict[str, Any],
    *,
    sut_vcpus: int,
    strict: bool,
) -> dict[str, Any]:
    """Normalize raw host telemetry and driver output into unit series, stages, KPIs, and validity."""
    scrape_interval_s = float(host_raw.get("scrape_interval_s") or 2)
    max_gap_s = max(6.0, 3.0 * scrape_interval_s)

    sut_raw = host_raw.get("sut") or {}
    loadgen_raw = host_raw.get("loadgen") or {}
    effective_sut_vcpus = int(sut_vcpus or sut_raw.get("vcpus") or 0)
    loadgen_vcpus = int(loadgen_raw.get("vcpus") or 0)

    sut_cpu_prep = prepare_cpu_counters(sut_raw.get("cpu_seconds") or {})
    lg_cpu_prep = prepare_cpu_counters(loadgen_raw.get("cpu_seconds") or {})

    c_cpu_raw = sut_raw.get("container_cpu_seconds") or {}
    c_cpu_ts, c_cpu_vals = prepare_series(counter_times(c_cpu_raw), c_cpu_raw.get("total"))
    c_cpu_unwrapped = unwrap_counter(c_cpu_vals)

    c_mem_raw = sut_raw.get("container_memory_bytes") or {}
    mem_ws_ts, mem_ws_vals = prepare_series(c_mem_raw.get("ts"), c_mem_raw.get("working_set"))
    mem_rss_ts, mem_rss_vals = prepare_series(c_mem_raw.get("ts"), c_mem_raw.get("anon"))

    net_raw = sut_raw.get("net_bytes") or {}
    net_times = counter_times(net_raw)
    net_rx_ts, net_rx_vals = prepare_series(net_times, net_raw.get("rx"))
    net_rx_unwrapped = unwrap_counter(net_rx_vals)
    net_tx_ts, net_tx_vals = prepare_series(net_times, net_raw.get("tx"))
    net_tx_unwrapped = unwrap_counter(net_tx_vals)

    throt_raw = sut_raw.get("container_throttled_seconds") or {}
    throt_ts, throt_vals = prepare_series(counter_times(throt_raw), throt_raw.get("value"))
    throt_unwrapped = unwrap_counter(throt_vals)

    series_t: list[float] = []
    series_stage: list[int] = []
    series_clients: list[int] = []
    series_rps: list[float] = []
    series_err_rate: list[float] = []
    series_lat: dict[str, list[float | None]] = {k: [] for k in LATENCY_SERIES_KEYS}
    series_sut_cpu: dict[str, list[float | None]] = {
        k: [] for k in ("total", "user", "system", "softirq")
    }
    series_cont_cpu: list[float | None] = []
    series_mem: dict[str, list[float | None]] = {"working_set": [], "rss": []}
    series_net: dict[str, list[float | None]] = {"rx": [], "tx": []}
    series_lg_cpu: list[float | None] = []
    series_sut_all_modes_rate: list[float | None] = []

    interval_phases: list[str] = []
    telemetry_complete = True

    for item in intervals:
        t_s = float(item["t_s"])
        t_end_s = float(item["t_end_s"])
        b_start = float(item["ts"])
        b_end = b_start + (t_end_s - t_s)

        series_t.append(t_s)
        series_stage.append(int(item["stage"]))
        series_clients.append(int(item["clients"]))
        series_rps.append(float(item["rps"]))
        interval_phases.append(str(item.get("phase", "")))

        reqs = int(item.get("requests", 0))
        errs = item.get("errors") or {}
        err_total = sum(int(v) for v in errs.values()) if isinstance(errs, dict) else 0
        series_err_rate.append(err_total / reqs if reqs > 0 else 0.0)

        lat = item.get("latency_ms") or {}
        for k in LATENCY_SERIES_KEYS:
            val = lat.get(k)
            series_lat[k].append(float(val) if val is not None else None)

        sut_pct, sut_all_modes = cpu_bucket_pct(
            sut_cpu_prep, effective_sut_vcpus, b_start, b_end, max_gap_s
        )
        series_sut_all_modes_rate.append(sut_all_modes)
        for k in ("total", "user", "system", "softirq"):
            series_sut_cpu[k].append(sut_pct[k])
            if sut_pct[k] is None:
                telemetry_complete = False

        c_rate = counter_rate_bucket(c_cpu_ts, c_cpu_unwrapped, b_start, b_end, max_gap_s)
        c_pct = (
            clamp_pct((c_rate / effective_sut_vcpus) * 100.0)
            if c_rate is not None and effective_sut_vcpus > 0
            else None
        )
        series_cont_cpu.append(c_pct)
        if c_pct is None:
            telemetry_complete = False

        ws_bytes = gauge_bucket(mem_ws_ts, mem_ws_vals, b_start, b_end, max_gap_s)
        rss_bytes = gauge_bucket(mem_rss_ts, mem_rss_vals, b_start, b_end, max_gap_s)
        ws_mb = ws_bytes / MB_BYTES if ws_bytes is not None else None
        rss_mb = rss_bytes / MB_BYTES if rss_bytes is not None else None
        series_mem["working_set"].append(ws_mb)
        series_mem["rss"].append(rss_mb)
        if ws_mb is None or rss_mb is None:
            telemetry_complete = False

        rx_rate = counter_rate_bucket(net_rx_ts, net_rx_unwrapped, b_start, b_end, max_gap_s)
        tx_rate = counter_rate_bucket(net_tx_ts, net_tx_unwrapped, b_start, b_end, max_gap_s)
        rx_mbps = (rx_rate * 8.0 / MB_BYTES) if rx_rate is not None else None
        tx_mbps = (tx_rate * 8.0 / MB_BYTES) if tx_rate is not None else None
        series_net["rx"].append(rx_mbps)
        series_net["tx"].append(tx_mbps)
        if rx_mbps is None or tx_mbps is None:
            telemetry_complete = False

        lg_pct, _ = cpu_bucket_pct(lg_cpu_prep, loadgen_vcpus, b_start, b_end, max_gap_s)
        lg_total = lg_pct["total"]
        series_lg_cpu.append(lg_total)
        if lg_total is None:
            telemetry_complete = False

    if strict and not telemetry_complete:
        raise ValueError(
            f"Incomplete host telemetry for unit {unit_meta.get('unit_id', '?')} in strict mode"
        )

    slo = scenario.get("slo") or {}
    slo_p99_ms = float(slo["p99_ms"])
    slo_max_err = float(slo["max_error_rate"])
    think_time_ms = float(scenario.get("think_time_ms") or 0.0)

    stages_out: list[dict[str, Any]] = []
    cpu_accounting_inconsistent = False
    for drv_stage in driver_summary.get("stages") or []:
        st_num = int(drv_stage["stage"])
        if st_num < 1:
            continue
        hold_indices = [
            idx
            for idx, (s, ph) in enumerate(zip(series_stage, interval_phases))
            if s == st_num and ph == "hold"
        ]
        st_all_modes = mean_non_null([series_sut_all_modes_rate[i] for i in hold_indices])
        if (
            effective_sut_vcpus > 0
            and st_all_modes is not None
            and abs(st_all_modes - effective_sut_vcpus) / effective_sut_vcpus > 0.03
        ):
            cpu_accounting_inconsistent = True
        st_sut_cpu = mean_non_null([series_sut_cpu["total"][i] for i in hold_indices])
        st_cont_cpu = mean_non_null([series_cont_cpu[i] for i in hold_indices])
        st_mem_mb = mean_non_null([series_mem["working_set"][i] for i in hold_indices])
        st_lg_cpu = mean_non_null([series_lg_cpu[i] for i in hold_indices])

        clients = int(drv_stage["clients"])
        raw_actual_tt = drv_stage.get("think_time_ms_actual")
        stage_think_ms = (
            float(raw_actual_tt)
            if raw_actual_tt is not None and float(raw_actual_tt) > 0.0
            else think_time_ms
        )
        offered_rps = (clients / (stage_think_ms / 1000.0)) if stage_think_ms > 0 else None

        st_lat = dict(drv_stage.get("latency_ms") or {})
        p99_val = st_lat.get("p99")
        st_err_rate = float(drv_stage["error_rate"])
        meets_slo = (
            p99_val is not None
            and float(p99_val) <= slo_p99_ms
            and st_err_rate <= slo_max_err
        )
        loadgen_limited = st_lg_cpu is not None and st_lg_cpu > 75.0

        stages_out.append({
            "stage": st_num,
            "clients": clients,
            "duration_s": drv_stage["duration_s"],
            "measured_s": float(drv_stage["measured_s"]),
            "offered_rps": offered_rps,
            "rps": float(drv_stage["rps"]),
            "error_rate": st_err_rate,
            "errors": dict(drv_stage.get("errors") or {}),
            "latency_ms": st_lat,
            "sut_cpu_pct": st_sut_cpu,
            "sut_container_cpu_pct": st_cont_cpu,
            "sut_mem_mb": st_mem_mb,
            "loadgen_cpu_pct": st_lg_cpu,
            "meets_slo": meets_slo,
            "loadgen_limited": loadgen_limited,
        })

    eligible_stages = [st for st in stages_out if not st["loadgen_limited"]]
    peak_stage_obj = (
        max(eligible_stages, key=lambda s: (s["rps"], s["stage"]))
        if eligible_stages
        else None
    )
    slo_candidates = [st for st in eligible_stages if st["meets_slo"]]
    slo_stage_obj = (
        max(slo_candidates, key=lambda s: (s["rps"], s["stage"]))
        if slo_candidates
        else None
    )

    requests_total = 0
    errors_total = 0
    for drv_stage in driver_summary.get("stages") or []:
        if int(drv_stage["stage"]) < 1:
            continue
        st_reqs = int(drv_stage.get("requests", 0))
        st_errs_map = drv_stage.get("errors")
        if isinstance(st_errs_map, dict) and st_errs_map:
            st_errs = sum(int(v) for v in st_errs_map.values())
        elif "ok" in drv_stage:
            st_errs = max(0, st_reqs - int(drv_stage["ok"]))
        else:
            st_errs = 0
        requests_total += st_reqs
        errors_total += st_errs
    overall_error_rate = (errors_total / requests_total) if requests_total > 0 else 0.0

    max_rps_within_slo = slo_stage_obj["rps"] if slo_stage_obj is not None else None
    peak_rps = peak_stage_obj["rps"] if peak_stage_obj is not None else None

    mem_mb_idle = _compute_idle_mem_mb(
        unit_meta, driver_summary, intervals, mem_ws_ts, mem_ws_vals
    )
    if mem_ws_vals:
        mem_mb_max: float | None = max(mem_ws_vals) / MB_BYTES
    else:
        mem_mb_max = max_non_null(series_mem["working_set"])

    startup_ms = (
        (unit_meta.get("start") or {}).get("startup_ms")
        if isinstance(unit_meta.get("start"), dict)
        else unit_meta.get("startup_ms")
    )

    kpis: dict[str, Any] = {
        "peak_rps": peak_rps,
        "peak_stage": peak_stage_obj["stage"] if peak_stage_obj is not None else None,
        "max_rps_within_slo": max_rps_within_slo,
        "slo_stage": slo_stage_obj["stage"] if slo_stage_obj is not None else None,
        "latency_ms_at_slo": slo_stage_obj["latency_ms"] if slo_stage_obj is not None else None,
        "latency_ms_at_peak": peak_stage_obj["latency_ms"] if peak_stage_obj is not None else None,
        "error_rate": overall_error_rate,
        "requests_total": requests_total,
        "errors_total": errors_total,
        "cpu_pct_at_slo": slo_stage_obj["sut_cpu_pct"] if slo_stage_obj is not None else None,
        "cpu_pct_at_peak": peak_stage_obj["sut_cpu_pct"] if peak_stage_obj is not None else None,
        "cpu_pct_max": max_non_null([st["sut_cpu_pct"] for st in stages_out]),
        "mem_mb_idle": mem_mb_idle,
        "mem_mb_at_slo": slo_stage_obj["sut_mem_mb"] if slo_stage_obj is not None else None,
        "mem_mb_max": mem_mb_max,
        "rps_per_vcpu": (
            (max_rps_within_slo / effective_sut_vcpus)
            if (max_rps_within_slo is not None and effective_sut_vcpus > 0)
            else None
        ),
        "startup_ms": float(startup_ms) if startup_ms is not None else None,
    }

    saturated = _is_saturated(eligible_stages, slo_stage_obj)

    loadgen_cpu_pct_max = max_non_null(series_lg_cpu)
    if len(throt_unwrapped) >= 2:
        throttled_s: float | None = max(0.0, throt_unwrapped[-1] - throt_unwrapped[0])
    elif len(throt_unwrapped) == 1:
        throttled_s = 0.0
    else:
        throttled_s = None

    conformance_passed = _extract_conformance_passed(unit_meta)
    stop_meta = unit_meta.get("stop") if isinstance(unit_meta.get("stop"), dict) else {}
    sut_restarts = int(stop_meta.get("restarts", unit_meta.get("sut_restarts", 0)) or 0)
    oom_killed = bool(stop_meta.get("oom_killed", unit_meta.get("oom_killed", False)))

    unit_measured_s = sum(st["measured_s"] for st in stages_out)
    if unit_measured_s <= 0.0:
        unit_measured_s = float((driver_summary.get("totals") or {}).get("measured_s") or 0.0)

    warnings: list[str] = []
    if not saturated:
        warnings.append("not_saturated")
    if any(st["loadgen_limited"] for st in stages_out) or (
        loadgen_cpu_pct_max is not None and loadgen_cpu_pct_max > 75.0
    ):
        warnings.append("loadgen_cpu_high")
    if overall_error_rate > slo_max_err:
        warnings.append("errors_above_slo")
    if throttled_s is not None and unit_measured_s > 0.0 and throttled_s >= 0.01 * unit_measured_s:
        warnings.append("cpu_throttled")
    if cpu_accounting_inconsistent:
        warnings.append("cpu_accounting_inconsistent")
    if not telemetry_complete:
        warnings.append("telemetry_incomplete")
    if sut_restarts > 0:
        warnings.append("sut_restarted")
    if oom_killed:
        warnings.append("oom_killed")

    validity_ok = (
        conformance_passed
        and (not oom_killed)
        and (sut_restarts == 0)
        and telemetry_complete
    )

    return {
        "unit_id": unit_meta["unit_id"],
        "trial": int(unit_meta["trial"]),
        "scenario": unit_meta["scenario"],
        "candidate": unit_meta["candidate"],
        "series": {
            "t": series_t,
            "stage": series_stage,
            "clients": series_clients,
            "rps": series_rps,
            "error_rate": series_err_rate,
            "latency_ms": series_lat,
            "sut_cpu_pct": series_sut_cpu,
            "sut_container_cpu_pct": series_cont_cpu,
            "sut_mem_mb": series_mem,
            "sut_net_mbps": series_net,
            "loadgen_cpu_pct": series_lg_cpu,
        },
        "stages": stages_out,
        "kpis": kpis,
        "validity": {
            "ok": validity_ok,
            "warnings": warnings,
            "saturated": saturated,
            "loadgen_cpu_pct_max": loadgen_cpu_pct_max,
            "throttled_s": throttled_s,
            "telemetry_complete": telemetry_complete,
            "conformance_passed": conformance_passed,
            "sut_restarts": sut_restarts,
            "oom_killed": oom_killed,
        },
    }
