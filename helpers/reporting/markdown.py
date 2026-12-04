"""Deterministic Markdown report and README block generators."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

WARNING_DESCRIPTIONS: dict[str, str] = {
    "not_saturated": (
        "Ramp ended before the SUT reached saturation; throughput KPIs are lower bounds "
        "and must not be used to rank candidates."
    ),
    "loadgen_cpu_high": "Load generator CPU exceeded 75% in at least one stage.",
    "errors_above_slo": "Error rate exceeded the configured SLO.",
    "cpu_throttled": "SUT cgroup experienced CPU throttling during the run.",
    "cpu_accounting_inconsistent": (
        "Host CPU all-modes rate differed from vCPU count by more than 3% in a measured stage; "
        "host CPU percentages fell back to self-normalization over all modes."
    ),
    "telemetry_incomplete": "One or more host telemetry samples were missing.",
    "sut_restarted": "SUT container or process restarted during a unit.",
    "oom_killed": "SUT was terminated by an out-of-memory (OOM) kill.",
}


def _md_cell(value: Any) -> str:
    text = str(value if value is not None else "—")
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip()


def _fmt_num(value: Any, decimals: int = 1, *, suffix: str = "", prefix: str = "") -> str:
    if value is None or isinstance(value, bool):
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(num):
        return "—"
    if decimals == 0:
        return f"{prefix}{num:,.0f}{suffix}"
    return f"{prefix}{num:,.{decimals}f}{suffix}"


def _fmt_pct(rate: Any, decimals: int = 3) -> str:
    if rate is None or isinstance(rate, bool):
        return "—"
    try:
        num = float(rate) * 100.0
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(num):
        return "—"
    return f"{num:.{decimals}f}%"


def _fmt_usd(value: Any, decimals: int = 4) -> str:
    return _fmt_num(value, decimals, prefix="$")


def _md_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    lines = [
        "| " + " | ".join(_md_cell(h) for h in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_md_cell(cell) for cell in row) + " |")
    return "\n".join(lines)


def _cand_display_map(summary: Mapping[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for cand in summary.get("candidates", []):
        if isinstance(cand, Mapping) and cand.get("name"):
            name = str(cand["name"])
            out[name] = str(cand.get("display_name") or name)
    return out


def format_verdict_text(
    verdict: Mapping[str, Any],
    display_names: Mapping[str, str],
    *,
    trials: int = 1,
) -> str:
    """Format a verdict strictly following contract 10.1 and 12 wording rules."""
    conclusive = bool(verdict.get("conclusive"))
    leader = verdict.get("leader")
    margin = verdict.get("margin_pct")
    note = str(verdict.get("note") or "").strip()

    note_lower = note.lower()
    has_trial_phrase = (
        "1 trial" in note_lower
        or "single trial" in note_lower
        or "run-to-run variation" in note_lower
        or f"{trials} trials" in note_lower
    )
    trial_suffix = (
        ""
        if has_trial_phrase
        else (
            " Single trial (1 trial): measures no run-to-run variation."
            if trials == 1
            else f" Median across {trials} trials."
        )
    )
    if conclusive and isinstance(leader, str) and leader:
        leader_label = display_names.get(leader, leader)
        margin_str = _fmt_num(margin, 1, suffix="%")
        detail = f" ({note})" if note else ""
        return (
            f"**Conclusive:** **{leader_label}** was faster by **{margin_str}** on "
            f"`max_rps_within_slo`{detail}.{trial_suffix}"
        )

    cleaned_note = note
    if cleaned_note.lower().startswith("inconclusive:"):
        cleaned_note = cleaned_note[len("inconclusive:") :].strip()
    elif cleaned_note.lower().startswith("inconclusive —") or cleaned_note.lower().startswith("inconclusive -"):
        cleaned_note = cleaned_note[len("inconclusive") + 2 :].strip()
    reason = cleaned_note or "Criteria for a conclusive verdict were not met."
    return f"**Inconclusive:** {reason}{trial_suffix}"


def _fmt_spread(value: Any, spread_entry: Any, decimals: int = 0) -> str:
    base = _fmt_num(value, decimals)
    if not isinstance(spread_entry, Mapping):
        return base
    lo = spread_entry.get("min")
    hi = spread_entry.get("max")
    if (
        isinstance(lo, (int, float))
        and isinstance(hi, (int, float))
        and not isinstance(lo, bool)
        and not isinstance(hi, bool)
        and lo != hi
    ):
        return f"{base} ({_fmt_num(lo, decimals)}–{_fmt_num(hi, decimals)})"
    return base


def _render_scenario_section(
    scenario: Mapping[str, Any],
    display_names: Mapping[str, str],
    *,
    trials: int,
    chart_prefix: str = "charts",
) -> list[str]:
    name = str(scenario.get("name", "scenario"))
    title = str(scenario.get("title") or name)
    desc = str(scenario.get("description") or "").strip()
    load = scenario.get("load") if isinstance(scenario.get("load"), Mapping) else {}
    slo = load.get("slo") if isinstance(load.get("slo"), Mapping) else {}
    verdict = scenario.get("verdict") if isinstance(scenario.get("verdict"), Mapping) else {}

    lines = [f"## Scenario: {title} (`{name}`)", ""]
    if desc:
        lines.extend([desc, ""])

    slo_parts = []
    if slo.get("p99_ms") is not None:
        slo_parts.append(f"p99 <= {slo['p99_ms']} ms")
    if slo.get("max_error_rate") is not None:
        slo_parts.append(f"error rate <= {_fmt_pct(slo['max_error_rate'], 2)}")
    driver = load.get("driver", "ramp-http")
    think_ms = load.get("think_time_ms")
    meta_bits = [f"**Driver:** `{driver}` (closed-loop stepped ramp)"]
    if think_ms is not None:
        meta_bits.append(f"**Think time:** {think_ms} ms")
    if slo_parts:
        meta_bits.append(f"**SLO:** {', '.join(slo_parts)}")
    lines.extend([" · ".join(meta_bits), ""])

    lines.extend([format_verdict_text(verdict, display_names, trials=trials), ""])

    # Headline table
    headline_rows: list[list[str]] = []
    for res in scenario.get("results", []):
        if not isinstance(res, Mapping):
            continue
        cname = str(res.get("candidate", ""))
        label = display_names.get(cname, cname)
        kpis = res.get("kpis") if isinstance(res.get("kpis"), Mapping) else {}
        spread = res.get("spread") if isinstance(res.get("spread"), Mapping) else {}
        lat_slo = (
            kpis.get("latency_ms_at_slo")
            if isinstance(kpis.get("latency_ms_at_slo"), Mapping)
            else {}
        )
        validity = res.get("validity") if isinstance(res.get("validity"), Mapping) else {}
        warnings = validity.get("warnings") or []
        status = "OK" if validity.get("ok", True) and not warnings else ", ".join(map(str, warnings))
        if not validity.get("ok", True) and not warnings:
            status = "INVALID"

        lat_str = (
            f"{_fmt_num(lat_slo.get('p50'), 2)} / "
            f"{_fmt_num(lat_slo.get('p99'), 2)} / "
            f"{_fmt_num(lat_slo.get('p999'), 2)}"
        )
        cpu_str = f"{_fmt_num(kpis.get('cpu_pct_at_slo'), 1, suffix='%')} / {_fmt_num(kpis.get('cpu_pct_max'), 1, suffix='%')}"
        mem_str = f"{_fmt_num(kpis.get('mem_mb_idle'), 1)} / {_fmt_num(kpis.get('mem_mb_max'), 1)}"
        cost_str = (
            f"{_fmt_usd(kpis.get('usd_per_million_requests'), 4)} / "
            f"{_fmt_usd(kpis.get('usd_per_million_requests_spot'), 4)}"
        )
        headline_rows.append(
            [
                label,
                _fmt_spread(kpis.get("max_rps_within_slo"), spread.get("max_rps_within_slo"), 0),
                _fmt_spread(kpis.get("peak_rps"), spread.get("peak_rps"), 0),
                lat_str,
                _fmt_pct(kpis.get("error_rate"), 3),
                cpu_str,
                mem_str,
                _fmt_num(kpis.get("rps_per_vcpu"), 0),
                cost_str,
                _fmt_num(kpis.get("startup_ms"), 0, suffix=" ms"),
                status,
            ]
        )

    lines.append(
        _md_table(
            [
                "Candidate",
                "Max RPS (SLO)",
                "Peak RPS",
                "p50 / p99 / p99.9 ms (SLO)",
                "Error Rate",
                "CPU (SLO / Max)",
                "Mem MB (Idle / Max)",
                "RPS / vCPU",
                "$/1M req (OD / Spot)",
                "Startup",
                "Status",
            ],
            headline_rows,
        )
    )
    lines.append("")

    # Charts
    lines.extend(
        [
            f"### {title} — Charts",
            "",
            f"![{title} Throughput]({chart_prefix}/{name}-rps.svg)",
            "",
            f"![{title} Latency]({chart_prefix}/{name}-latency.svg)",
            "",
            f"![{title} SUT CPU]({chart_prefix}/{name}-cpu.svg)",
            "",
            f"![{title} SUT Memory]({chart_prefix}/{name}-memory.svg)",
            "",
        ]
    )

    # Stage tables
    lines.extend([f"### {title} — Stage Breakdown", ""])
    for res in scenario.get("results", []):
        if not isinstance(res, Mapping):
            continue
        cname = str(res.get("candidate", ""))
        label = display_names.get(cname, cname)
        stages = res.get("stages") or []
        lines.append(f"#### {label}")
        lines.append("")
        if not stages:
            lines.extend(["_No stage data recorded._", ""])
            continue
        stage_rows: list[list[str]] = []
        for st in stages:
            if not isinstance(st, Mapping):
                continue
            lat = st.get("latency_ms") if isinstance(st.get("latency_ms"), Mapping) else {}
            stage_rows.append(
                [
                    str(st.get("stage", "—")),
                    _fmt_num(st.get("clients"), 0),
                    _fmt_num(st.get("offered_rps"), 0),
                    _fmt_num(st.get("rps"), 0),
                    _fmt_pct(st.get("error_rate"), 3),
                    _fmt_num(lat.get("p50"), 2),
                    _fmt_num(lat.get("p95"), 2),
                    _fmt_num(lat.get("p99"), 2),
                    _fmt_num(lat.get("p999"), 2),
                    _fmt_num(st.get("sut_cpu_pct"), 1, suffix="%"),
                    _fmt_num(st.get("loadgen_cpu_pct"), 1, suffix="%"),
                    _fmt_num(st.get("sut_mem_mb"), 1),
                    "yes" if st.get("meets_slo") else "no",
                    "YES" if st.get("loadgen_limited") else "no",
                ]
            )
        lines.append(
            _md_table(
                [
                    "Stage",
                    "Clients",
                    "Offered RPS",
                    "Measured RPS",
                    "Error Rate",
                    "p50 ms",
                    "p95 ms",
                    "p99 ms",
                    "p99.9 ms",
                    "SUT CPU",
                    "Loadgen CPU",
                    "Mem MB",
                    "SLO",
                    "LG Limited",
                ],
                stage_rows,
            )
        )
        lines.append("")

    return lines


def _collect_scoped_warnings(
    summary: Mapping[str, Any],
    display_names: Mapping[str, str],
) -> list[tuple[str, str]]:
    """Return [(scope_label, warning_code)] attributing each warning to scenario/candidate."""
    by_code_scopes: dict[str, list[tuple[str, list[str]]]] = {}
    for scen in summary.get("scenarios", []):
        if not isinstance(scen, Mapping):
            continue
        stitle = str(scen.get("title") or scen.get("name") or "scenario")
        cand_by_warn: dict[str, list[str]] = {}
        for res in scen.get("results", []):
            if not isinstance(res, Mapping):
                continue
            cname = str(res.get("candidate", ""))
            clabel = display_names.get(cname, cname)
            rv = res.get("validity") if isinstance(res.get("validity"), Mapping) else {}
            for w in rv.get("warnings") or []:
                ws = str(w)
                cand_by_warn.setdefault(ws, [])
                if clabel and clabel not in cand_by_warn[ws]:
                    cand_by_warn[ws].append(clabel)
        for ws, cands in cand_by_warn.items():
            by_code_scopes.setdefault(ws, []).append((stitle, cands))

    out: list[tuple[str, str]] = []
    seen_codes: set[str] = set()
    for ws, scen_entries in by_code_scopes.items():
        seen_codes.add(ws)
        for stitle, cands in scen_entries:
            scope = f"{stitle} ({', '.join(cands)})" if cands else stitle
            out.append((scope, ws))

    validity = summary.get("validity") if isinstance(summary.get("validity"), Mapping) else {}
    for w in validity.get("warnings") or []:
        ws = str(w)
        if ws not in seen_codes:
            seen_codes.add(ws)
            out.append(("Run-level", ws))
    return out


def _collect_all_warnings(summary: Mapping[str, Any]) -> list[str]:
    seen: list[str] = []
    validity = summary.get("validity") if isinstance(summary.get("validity"), Mapping) else {}
    for w in validity.get("warnings") or []:
        ws = str(w)
        if ws not in seen:
            seen.append(ws)
    for scen in summary.get("scenarios", []):
        if not isinstance(scen, Mapping):
            continue
        for res in scen.get("results", []):
            if not isinstance(res, Mapping):
                continue
            rv = res.get("validity") if isinstance(res.get("validity"), Mapping) else {}
            for w in rv.get("warnings") or []:
                ws = str(w)
                if ws not in seen:
                    seen.append(ws)
    return seen


def render_run_report(summary: Mapping[str, Any]) -> str:
    """Render deterministic report.md for a single registered run."""
    bm = summary.get("benchmark") if isinstance(summary.get("benchmark"), Mapping) else {}
    slug = str(bm.get("slug", "benchmark"))
    title = str(bm.get("title") or slug)
    question = str(bm.get("question") or "").strip()
    run_id = str(summary.get("run_id", ""))
    env = summary.get("environment") if isinstance(summary.get("environment"), Mapping) else {}
    git_info = summary.get("git") if isinstance(summary.get("git"), Mapping) else {}
    cfg = summary.get("config") if isinstance(summary.get("config"), Mapping) else {}
    trials = int(cfg.get("trials", 1) or 1)
    pricing = summary.get("pricing") if isinstance(summary.get("pricing"), Mapping) else {}
    validity = summary.get("validity") if isinstance(summary.get("validity"), Mapping) else {}
    display_names = _cand_display_map(summary)

    lines: list[str] = [f"# {title} — Run `{run_id}`", ""]
    if env.get("provider") == "local" or summary.get("profile") == "smoke":
        lines.extend(
            [
                "> **Local smoke run:** Executed locally to verify the pipeline; "
                "these numbers say nothing about the candidates and are never published.",
                "",
            ]
        )
    if question:
        lines.extend([f"> {question}", ""])

    lines.extend(
        [
            f"- **Benchmark:** `{slug}`",
            f"- **Run ID:** `{run_id}` (started `{summary.get('started_at', '—')}`, finished `{summary.get('finished_at', '—')}`)",
            f"- **Commit:** `{str(git_info.get('commit', '—'))[:12]}` (dirty: `{'yes' if git_info.get('dirty') else 'no'}`)",
            f"- **Environment:** `{env.get('provider', '—')}` · region `{env.get('region', '—')}` · zone `{env.get('zone', '—')}` · provisioning `{env.get('provisioning', '—')}` · epochs `{env.get('epochs', 1)}` · preemptions `{env.get('preemptions', 0)}`",
            f"- **Trials:** `{trials}` ({'single trial — measures no run-to-run variation' if trials == 1 else f'{trials} trials, median reported'})",
            "- **Load model:** closed-loop stepped ramp (`clients` wait `think_time_ms` between responses; not an open-loop arrival rate)",
            "",
        ]
    )

    scoped_warnings = _collect_scoped_warnings(summary, display_names)
    if not validity.get("ok", True) or scoped_warnings:
        lines.extend(["## Warnings & Validity", ""])
        lines.append(f"- **Run valid:** `{'yes' if validity.get('ok', True) else 'no'}`")
        for scope, w in scoped_warnings:
            desc = WARNING_DESCRIPTIONS.get(w, "See run summary JSON for details.")
            lines.append(f"- **{scope}** — `{w}`: {desc}")
        lines.append("")

    for scen in summary.get("scenarios", []):
        if isinstance(scen, Mapping):
            lines.extend(_render_scenario_section(scen, display_names, trials=trials))

    # Environment & Cost
    lines.extend(["## Environment & Cost", ""])
    hosts = env.get("hosts") if isinstance(env.get("hosts"), Mapping) else {}
    host_rows: list[list[str]] = []
    for role in ("sut", "loadgen", "dependency"):
        h = hosts.get(role)
        if not isinstance(h, Mapping) or not h:
            continue
        host_rows.append(
            [
                role,
                str(h.get("machine_type", "—")),
                str(h.get("vcpus", "—")),
                str(h.get("memory_mb", "—")),
                str(h.get("arch", "—")),
                str(h.get("cpu_model", "—")),
                str(h.get("kernel", "—")),
                str(h.get("os", "—")),
                str(h.get("container_runtime", "—")),
            ]
        )
    if host_rows:
        lines.append(
            _md_table(
                ["Role", "Machine Type", "vCPUs", "Memory MB", "Arch", "CPU Model", "Kernel", "OS", "Runtime"],
                host_rows,
            )
        )
        lines.append("")

    sut_rates = (
        pricing.get("sut_usd_per_hour")
        if isinstance(pricing.get("sut_usd_per_hour"), Mapping)
        else {}
    )
    lines.extend(
        [
            f"- **Pricing snapshot:** `{pricing.get('snapshot', '—')}` (`{pricing.get('region', '—')}`, {pricing.get('currency', 'USD')})",
            f"- **SUT hourly rate:** On-Demand `{_fmt_usd(sut_rates.get('on_demand'), 4)}/hr` · Spot `{_fmt_usd(sut_rates.get('spot'), 4)}/hr`",
            f"- **Estimated run compute cost:** `{_fmt_usd(pricing.get('run_cost_estimate_usd'), 4)}` ({pricing.get('basis', 'compute list price, disks and network not included')})",
            "",
        ]
    )

    # Candidates
    cand_rows: list[list[str]] = []
    for cand in summary.get("candidates", []):
        if not isinstance(cand, Mapping):
            continue
        tuning = cand.get("tuning") if isinstance(cand.get("tuning"), Mapping) else {}
        tuning_str = ", ".join(f"{k}={v}" for k, v in sorted(tuning.items())) or "—"
        size_mb = (
            float(cand["image_size_bytes"]) / 1_000_000.0
            if isinstance(cand.get("image_size_bytes"), (int, float))
            else None
        )
        cand_rows.append(
            [
                str(cand.get("display_name") or cand.get("name", "—")),
                f"{cand.get('language', '—')} {cand.get('language_version', '')}".strip(),
                f"{cand.get('framework', '—')} {cand.get('framework_version', '')}".strip(),
                tuning_str,
                _fmt_num(size_mb, 1, suffix=" MB"),
                _fmt_num(cand.get("build_seconds"), 1, suffix=" s"),
            ]
        )
    if cand_rows:
        lines.extend(["## Candidates", ""])
        lines.append(
            _md_table(
                ["Candidate", "Language", "Framework", "Tuning", "Image Size", "Build Time"],
                cand_rows,
            )
        )
        lines.append("")

    # Parity Matrix
    parity = summary.get("parity") or []
    if parity:
        cand_names = [
            str(c.get("name", ""))
            for c in summary.get("candidates", [])
            if isinstance(c, Mapping) and c.get("name")
        ]
        p_headers = ["Aspect", *[display_names.get(n, n) for n in cand_names]]
        p_rows: list[list[str]] = []
        for row in parity:
            if not isinstance(row, Mapping):
                continue
            aspect = str(row.get("aspect") or row.get("id") or "—")
            if "same" in row and row["same"] is not None:
                same_val = str(row["same"])
                p_rows.append([aspect, *[same_val for _ in cand_names]])
            else:
                vals = row.get("values") if isinstance(row.get("values"), Mapping) else {}
                p_rows.append([aspect, *[str(vals.get(n, "—")) for n in cand_names]])
        lines.extend(["## Parity Matrix", "", _md_table(p_headers, p_rows), ""])

    # Reproduction
    lines.extend(
        [
            "## How to Reproduce",
            "",
            "```bash",
            f"git checkout {git_info.get('commit', '<commit>')}",
            f"./bench validate {slug}",
            f"./run_benchmark.sh {slug} --local          # local smoke verification",
            f"./run_benchmark.sh {slug} --trials {trials}       # cloud run on GCP",
            "```",
            "",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def _headline_summary_cell(
    headline: Sequence[Mapping[str, Any]],
    cand_names: Mapping[str, str],
) -> tuple[str, str]:
    if not headline:
        return ("—", "—")
    val_parts: list[str] = []
    verdict_parts: list[str] = []
    for item in headline:
        scen_title = str(item.get("title") or item.get("scenario") or "")
        values = item.get("values") if isinstance(item.get("values"), Mapping) else {}
        kv = ", ".join(
            f"{cand_names.get(str(k), str(k))}: {_fmt_num(v, 0)}"
            for k, v in values.items()
        )
        val_parts.append(f"{scen_title}: {kv}" if kv else f"{scen_title}: —")
        if item.get("conclusive") and item.get("leader"):
            leader_name = cand_names.get(str(item["leader"]), str(item["leader"]))
            margin = _fmt_num(item.get("margin_pct"), 1, suffix="%")
            verdict_parts.append(f"{scen_title}: {leader_name} +{margin}")
        else:
            verdict_parts.append(f"{scen_title}: Inconclusive")
    return ("<br>".join(val_parts), "<br>".join(verdict_parts))


def render_catalog_block(index_data: Mapping[str, Any]) -> str:
    """Render the root README.md `catalog` block from results/index.json."""
    benchmarks = index_data.get("benchmarks") or []
    if not benchmarks:
        return "_No benchmarks are configured yet._"

    has_any_run = any(bool(b.get("runs")) for b in benchmarks if isinstance(b, Mapping))
    lines: list[str] = []
    if not has_any_run:
        lines.extend(
            [
                "> **No registered cloud benchmark runs exist yet.** "
                "Local smoke runs verify the pipeline only and are never published here.",
                "",
            ]
        )

    rows: list[list[str]] = []
    for bm in benchmarks:
        if not isinstance(bm, Mapping):
            continue
        slug = str(bm.get("slug", ""))
        title = str(bm.get("title") or slug)
        runs = bm.get("runs") or []
        cand_names = {
            str(c["name"]): str(c.get("display_name") or c["name"])
            for c in bm.get("candidates", [])
            if isinstance(c, Mapping) and c.get("name")
        }
        bm_link = f"[{_md_cell(title)}](benchmarks/{slug}/README.md)"
        spec_link = f"[spec](specs/{slug}.md)"
        if not runs:
            rows.append([bm_link, "No cloud runs yet", "—", "—", "—", spec_link])
            continue
        latest = runs[0]
        run_id = str(latest.get("run_id", ""))
        run_link = f"[`{run_id}`](benchmarks/{slug}/results/{run_id}/report.md)"
        env = latest.get("environment") if isinstance(latest.get("environment"), Mapping) else {}
        env_str = (
            f"{env.get('sut_machine_type', '—')} / {env.get('loadgen_machine_type', '—')} "
            f"({env.get('region', '—')}, {env.get('provisioning', '—')})"
        )
        trials = int(latest.get("trials", 1) or 1)
        vals_str, verdict_str = _headline_summary_cell(latest.get("headline") or [], cand_names)
        if trials == 1:
            verdict_str = f"{verdict_str} (1 trial)"
        rows.append([bm_link, run_link, env_str, vals_str, verdict_str, spec_link])

    lines.append(
        _md_table(
            ["Benchmark", "Latest Run", "Environment", "Max RPS within SLO", "Verdict", "Spec"],
            rows,
        )
    )
    return "\n".join(lines)


def render_benchmark_results_block(
    benchmark_entry: Mapping[str, Any],
    latest_summary: Mapping[str, Any] | None = None,
) -> str:
    """Render the benchmarks/<slug>/README.md `results` block."""
    slug = str(benchmark_entry.get("slug", ""))
    runs = benchmark_entry.get("runs") or []
    if not runs or latest_summary is None:
        return (
            f"> **No registered cloud benchmark runs exist yet for `{slug}`.**\n"
            "> Local smoke runs are never published as results. "
            f"See [`specs/{slug}.md`](../../specs/{slug}.md) for the design and verification status."
        )

    run_id = str(runs[0].get("run_id", ""))
    display_names = _cand_display_map(latest_summary)
    trials = int((latest_summary.get("config") or {}).get("trials", 1) or 1)
    env = latest_summary.get("environment") or {}

    lines = [
        f"Latest registered run: [`{run_id}`](results/{run_id}/report.md) · "
        f"`{env.get('provider', 'gcp')}` `{env.get('region', '—')}` (`{env.get('provisioning', 'spot')}`) · "
        f"`{trials}` {'trial (single trial — measures no run-to-run variation)' if trials == 1 else 'trials'}",
        "",
    ]

    for scen in latest_summary.get("scenarios", []):
        if not isinstance(scen, Mapping):
            continue
        sname = str(scen.get("name", ""))
        stitle = str(scen.get("title") or sname)
        verdict = scen.get("verdict") if isinstance(scen.get("verdict"), Mapping) else {}
        lines.append(f"### {stitle}")
        lines.append("")
        lines.append(format_verdict_text(verdict, display_names, trials=trials))
        lines.append("")
        rows: list[list[str]] = []
        for res in scen.get("results", []):
            if not isinstance(res, Mapping):
                continue
            cname = str(res.get("candidate", ""))
            kpis = res.get("kpis") if isinstance(res.get("kpis"), Mapping) else {}
            lat = kpis.get("latency_ms_at_slo") if isinstance(kpis.get("latency_ms_at_slo"), Mapping) else {}
            rows.append(
                [
                    display_names.get(cname, cname),
                    _fmt_num(kpis.get("max_rps_within_slo"), 0),
                    _fmt_num(kpis.get("peak_rps"), 0),
                    _fmt_num(lat.get("p99"), 2, suffix=" ms"),
                    _fmt_pct(kpis.get("error_rate"), 3),
                    _fmt_num(kpis.get("cpu_pct_at_slo"), 1, suffix="%"),
                    _fmt_num(kpis.get("mem_mb_max"), 1, suffix=" MB"),
                ]
            )
        lines.append(
            _md_table(
                ["Candidate", "Max RPS (SLO)", "Peak RPS", "p99 (SLO)", "Error Rate", "CPU (SLO)", "Mem Max"],
                rows,
            )
        )
        lines.append("")
        lines.append(f"![{stitle} RPS](results/{run_id}/charts/{sname}-rps.svg)")
        lines.append("")
        lines.append(f"![{stitle} Latency](results/{run_id}/charts/{sname}-latency.svg)")
        lines.append("")

    if len(runs) > 1:
        lines.extend(["### Registered Runs", ""])
        hist_rows = []
        for r in runs:
            rid = str(r.get("run_id", ""))
            hist_rows.append(
                [
                    f"[`{rid}`](results/{rid}/report.md)",
                    str(r.get("started_at", "—")),
                    str(r.get("trials", 1)),
                    "yes" if r.get("valid", True) else "no",
                    str(r.get("warnings", 0)),
                ]
            )
        lines.append(_md_table(["Run ID", "Started", "Trials", "Valid", "Warnings"], hist_rows))

    return "\n".join(lines).rstrip()


def replace_marked_block(content: str, marker_name: str, body: str) -> str | None:
    """Replace content between <!-- perfbench:begin NAME --> and <!-- perfbench:end NAME -->."""
    begin_tag = f"<!-- perfbench:begin {marker_name} -->"
    end_tag = f"<!-- perfbench:end {marker_name} -->"
    begin_idx = content.find(begin_tag)
    end_idx = content.find(end_tag)
    if begin_idx == -1 or end_idx == -1 or end_idx < begin_idx:
        return None
    before = content[: begin_idx + len(begin_tag)]
    after = content[end_idx:]
    clean_body = body.strip("\n")
    inner = f"\n{clean_body}\n" if clean_body else "\n"
    return f"{before}{inner}{after}"
