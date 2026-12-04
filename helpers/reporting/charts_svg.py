"""Deterministic, stdlib-only SVG chart generators for GitHub light and dark modes."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from xml.sax.saxutils import escape

DEFAULT_PALETTE: tuple[str, ...] = (
    "#0d7674",  # deep teal
    "#d97706",  # warm amber
    "#c81e1e",  # crimson
    "#2563eb",  # cobalt
    "#059669",  # emerald
    "#b45309",  # copper
)

_SVG_STYLE = """  <style>
    .pb-bg { fill: #ffffff; stroke: #d0d7de; }
    .pb-plot-bg { fill: #f8fafc; }
    .pb-grid { stroke: #e2e8f0; stroke-width: 1; }
    .pb-axis { stroke: #64748b; stroke-width: 1.2; }
    .pb-title { fill: #0f172a; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; font-size: 15px; font-weight: 700; }
    .pb-sub { fill: #475569; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; font-size: 11.5px; }
    .pb-tick { fill: #475569; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px; }
    .pb-label { fill: #334155; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; font-size: 11.5px; font-weight: 600; }
    .pb-legend { fill: #0f172a; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; font-size: 11.5px; font-weight: 500; }
    .pb-slo { stroke: #dc2626; stroke-width: 1.3; stroke-dasharray: 5 4; }
    .pb-slo-text { fill: #dc2626; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 10.5px; font-weight: 600; }
    @media (prefers-color-scheme: dark) {
      .pb-bg { fill: #0d1117; stroke: #30363d; }
      .pb-plot-bg { fill: #161b22; }
      .pb-grid { stroke: #21262d; }
      .pb-axis { stroke: #8b949e; }
      .pb-title { fill: #f0f6fc; }
      .pb-sub { fill: #9ea7b3; }
      .pb-tick { fill: #9ea7b3; }
      .pb-label { fill: #c9d1d9; }
      .pb-legend { fill: #f0f6fc; }
      .pb-slo { stroke: #f87171; }
      .pb-slo-text { fill: #f87171; }
    }
  </style>"""


@dataclass(frozen=True)
class CandidateSeries:
    """Resolved time-series data for one candidate in one scenario."""

    name: str
    display_name: str
    color: str
    trial: int
    t: list[float]
    stage: list[int | None]
    clients: list[int | None]
    rps: list[float | None]
    p50: list[float | None]
    p99: list[float | None]
    cpu_total: list[float | None]
    loadgen_cpu: list[float | None]
    mem_working_set: list[float | None]


def candidate_color(candidate: Mapping[str, Any], index: int) -> str:
    """Return candidate color or deterministic palette fallback."""
    raw = candidate.get("color")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return DEFAULT_PALETTE[index % len(DEFAULT_PALETTE)]


def select_median_trial(result_entry: Mapping[str, Any]) -> int:
    """Pick the trial number whose max_rps_within_slo is the median (lower on even count)."""
    trials = result_entry.get("trials")
    if not isinstance(trials, list) or not trials:
        return 1
    ranked: list[tuple[int, float, int]] = []
    for item in trials:
        if not isinstance(item, Mapping):
            continue
        t_num = int(item.get("trial", 1))
        kpis = item.get("kpis") if isinstance(item.get("kpis"), Mapping) else {}
        val = kpis.get("max_rps_within_slo")
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            ranked.append((0, float(val), t_num))
        else:
            ranked.append((1, 0.0, t_num))
    if not ranked:
        return 1
    ranked.sort(key=lambda x: (x[0], x[1], x[2]))
    return ranked[(len(ranked) - 1) // 2][2]


def _num_list(values: Any, length: int) -> list[float | None]:
    if not isinstance(values, list):
        return [None] * length
    out: list[float | None] = []
    for i in range(length):
        v = values[i] if i < len(values) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            out.append(float(v))
        else:
            out.append(None)
    return out


def _int_list(values: Any, length: int) -> list[int | None]:
    if not isinstance(values, list):
        return [None] * length
    out: list[int | None] = []
    for i in range(length):
        v = values[i] if i < len(values) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out.append(int(v))
        else:
            out.append(None)
    return out


def extract_scenario_series(
    summary: Mapping[str, Any],
    timeseries: Mapping[str, Any] | None,
    scenario_name: str,
) -> list[CandidateSeries]:
    """Extract the median-trial series for every candidate in a scenario."""
    if not isinstance(timeseries, Mapping):
        return []

    candidates_meta: dict[str, tuple[str, str]] = {}
    for idx, cand in enumerate(summary.get("candidates", [])):
        if not isinstance(cand, Mapping):
            continue
        name = str(cand.get("name", ""))
        if name:
            candidates_meta[name] = (
                str(cand.get("display_name") or name),
                candidate_color(cand, idx),
            )

    median_trials: dict[str, int] = {}
    cand_order: list[str] = []
    for scen in summary.get("scenarios", []):
        if isinstance(scen, Mapping) and scen.get("name") == scenario_name:
            for res in scen.get("results", []):
                if not isinstance(res, Mapping):
                    continue
                cname = str(res.get("candidate", ""))
                if cname:
                    cand_order.append(cname)
                    median_trials[cname] = select_median_trial(res)

    raw_series = timeseries.get("series")
    if not isinstance(raw_series, list):
        return []

    by_cand_trial: dict[tuple[str, int], Mapping[str, Any]] = {}
    fallback_by_cand: dict[str, Mapping[str, Any]] = {}
    for entry in raw_series:
        if not isinstance(entry, Mapping) or entry.get("scenario") != scenario_name:
            continue
        cname = str(entry.get("candidate", ""))
        if not cname:
            continue
        trial = int(entry.get("trial", 1))
        by_cand_trial[(cname, trial)] = entry
        fallback_by_cand.setdefault(cname, entry)
        if cname not in cand_order:
            cand_order.append(cname)

    result: list[CandidateSeries] = []
    for idx, cname in enumerate(cand_order):
        target_trial = median_trials.get(cname, 1)
        entry = by_cand_trial.get((cname, target_trial)) or fallback_by_cand.get(cname)
        if entry is None:
            continue
        t_raw = entry.get("t")
        if not isinstance(t_raw, list) or not t_raw:
            continue
        t_vals = [float(x) for x in t_raw if isinstance(x, (int, float))]
        n = len(t_vals)
        if n == 0:
            continue
        lat = entry.get("latency_ms") if isinstance(entry.get("latency_ms"), Mapping) else {}
        cpu = entry.get("sut_cpu_pct") if isinstance(entry.get("sut_cpu_pct"), Mapping) else {}
        mem = entry.get("sut_mem_mb") if isinstance(entry.get("sut_mem_mb"), Mapping) else {}
        display_name, color = candidates_meta.get(
            cname, (cname, DEFAULT_PALETTE[idx % len(DEFAULT_PALETTE)])
        )
        result.append(
            CandidateSeries(
                name=cname,
                display_name=display_name,
                color=color,
                trial=int(entry.get("trial", target_trial)),
                t=t_vals,
                stage=_int_list(entry.get("stage"), n),
                clients=_int_list(entry.get("clients"), n),
                rps=_num_list(entry.get("rps"), n),
                p50=_num_list(lat.get("p50"), n),
                p99=_num_list(lat.get("p99"), n),
                cpu_total=_num_list(cpu.get("total"), n),
                loadgen_cpu=_num_list(entry.get("loadgen_cpu_pct"), n),
                mem_working_set=_num_list(mem.get("working_set"), n),
            )
        )
    return result


def _nice_max(val: float, *, min_floor: float = 1.0) -> float:
    if val <= 0 or not math.isfinite(val):
        return min_floor
    padded = val * 1.1
    exp = 10 ** math.floor(math.log10(padded))
    frac = padded / exp
    if frac <= 1.0:
        nice = 1.0
    elif frac <= 1.5:
        nice = 1.5
    elif frac <= 2.0:
        nice = 2.0
    elif frac <= 2.5:
        nice = 2.5
    elif frac <= 5.0:
        nice = 5.0
    else:
        nice = 10.0
    return max(min_floor, nice * exp)


def _fmt_tick(val: float, unit: str) -> str:
    if unit == "rps":
        if val >= 1_000_000:
            return f"{val / 1_000_000:.1f}M"
        if val >= 1_000:
            return f"{val / 1_000:.0f}k" if val % 1000 == 0 else f"{val / 1_000:.1f}k"
        return f"{val:.0f}"
    if unit == "pct":
        return f"{val:.0f}%"
    if unit == "ms":
        if val >= 100:
            return f"{val:.0f}"
        if val >= 10:
            return f"{val:.1f}"
        return f"{val:.2f}".rstrip("0").rstrip(".")
    if val >= 1000:
        return f"{val:,.0f}"
    if val >= 10:
        return f"{val:.0f}"
    return f"{val:.1f}"


def _build_polyline_paths(
    t_vals: Sequence[float],
    y_vals: Sequence[float | None],
    *,
    x_min: float,
    x_span: float,
    y_min: float,
    y_span: float,
    pad_l: float,
    pad_t: float,
    plot_w: float,
    plot_h: float,
) -> list[str]:
    segments: list[list[str]] = []
    current: list[str] = []
    for t, y in zip(t_vals, y_vals):
        if y is None or not math.isfinite(y):
            if current:
                segments.append(current)
                current = []
            continue
        xp = pad_l + ((t - x_min) / x_span) * plot_w
        yp = pad_t + plot_h - ((y - y_min) / y_span) * plot_h
        yp = max(pad_t, min(pad_t + plot_h, yp))
        current.append(f"{xp:.1f},{yp:.1f}")
    if current:
        segments.append(current)
    return [" ".join(seg) for seg in segments if seg]


@dataclass(frozen=True)
class _LineTrace:
    label: str
    color: str
    t: Sequence[float]
    values: Sequence[float | None]
    dashed: bool = False
    width: float = 2.2


def _render_timeseries_svg(
    *,
    title: str,
    subtitle: str,
    y_label: str,
    y_unit: str,
    traces: Sequence[_LineTrace],
    y_fixed_max: float | None = None,
    slo_line: tuple[float, str] | None = None,
) -> str:
    width, height = 820, 380
    pad_l, pad_r, pad_t, pad_b = 72, 26, 76, 52
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    all_t: list[float] = []
    all_y: list[float] = []
    for tr in traces:
        all_t.extend(tr.t)
        for v in tr.values:
            if v is not None and math.isfinite(v):
                all_y.append(v)

    if not all_t or not all_y:
        lines = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
            f'width="{width}" height="{height}" role="img">',
            f"  <title>{escape(title)}</title>",
            f"  <desc>{escape(subtitle)}</desc>",
            _SVG_STYLE,
            f'  <rect class="pb-bg" x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="10" fill="#ffffff" stroke="#d0d7de"/>',
            f'  <text class="pb-title" x="24" y="28" fill="#0f172a">{escape(title)}</text>',
            f'  <text class="pb-sub" x="24" y="46" fill="#475569">{escape(subtitle)}</text>',
            f'  <rect class="pb-plot-bg" x="{pad_l}" y="{pad_t}" width="{plot_w}" height="{plot_h}" rx="4" fill="#f8fafc"/>',
            f'  <text class="pb-sub" x="{pad_l + plot_w / 2:.1f}" y="{pad_t + plot_h / 2:.1f}" text-anchor="middle" fill="#475569">No time-series samples available.</text>',
            "</svg>",
        ]
        return "\n".join(lines) + "\n"

    x_min = min(all_t)
    x_max = max(all_t)
    x_span = max(1.0, x_max - x_min)

    y_min = 0.0
    max_val = max(all_y)
    subtitle_effective = subtitle
    if slo_line is not None and slo_line[0] > 0:
        if slo_line[0] > max_val * 2.5:
            subtitle_effective = f"{subtitle} · {slo_line[1]} (above chart)"
        else:
            max_val = max(max_val, slo_line[0] * 1.1)
    y_max = y_fixed_max if y_fixed_max is not None else _nice_max(max_val, min_floor=1.0)
    y_span = max(1e-6, y_max - y_min)

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img">',
        f"  <title>{escape(title)}</title>",
        f"  <desc>{escape(subtitle_effective)}</desc>",
        _SVG_STYLE,
        f'  <rect class="pb-bg" x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="10" fill="#ffffff" stroke="#d0d7de"/>',
        f'  <text class="pb-title" x="24" y="28" fill="#0f172a">{escape(title)}</text>',
        f'  <text class="pb-sub" x="24" y="46" fill="#475569">{escape(subtitle_effective)}</text>',
    ]

    # Legend row at top right/left
    lx = 24.0
    ly = 64.0
    seen_legend: set[tuple[str, str, bool]] = set()
    for tr in traces:
        key = (tr.label, tr.color, tr.dashed)
        if key in seen_legend:
            continue
        seen_legend.add(key)
        dash = ' stroke-dasharray="4 3"' if tr.dashed else ""
        lines.append(
            f'  <line x1="{lx:.1f}" y1="{ly - 4:.1f}" x2="{lx + 18:.1f}" y2="{ly - 4:.1f}" '
            f'stroke="{escape(tr.color)}" stroke-width="{tr.width:.1f}"{dash}/>'
        )
        lines.append(
            f'  <text class="pb-legend" x="{lx + 24:.1f}" y="{ly:.1f}" fill="#0f172a">{escape(tr.label)}</text>'
        )
        lx += 36 + len(tr.label) * 7.2

    lines.append(
        f'  <rect class="pb-plot-bg" x="{pad_l}" y="{pad_t}" width="{plot_w}" height="{plot_h}" rx="4" fill="#f8fafc"/>'
    )

    # Horizontal grid + Y ticks (5 steps)
    for step in range(5):
        frac = step / 4.0
        yv = y_min + frac * y_span
        yp = pad_t + plot_h - frac * plot_h
        lines.append(
            f'  <line class="pb-grid" x1="{pad_l}" y1="{yp:.1f}" x2="{pad_l + plot_w}" y2="{yp:.1f}" stroke="#e2e8f0"/>'
        )
        lines.append(
            f'  <text class="pb-tick" x="{pad_l - 8}" y="{yp + 4:.1f}" text-anchor="end" fill="#475569">{escape(_fmt_tick(yv, y_unit))}</text>'
        )

    # Vertical grid + X ticks (6 steps)
    for step in range(6):
        frac = step / 5.0
        xv = x_min + frac * x_span
        xp = pad_l + frac * plot_w
        lines.append(
            f'  <line class="pb-grid" x1="{xp:.1f}" y1="{pad_t}" x2="{xp:.1f}" y2="{pad_t + plot_h}" stroke="#e2e8f0"/>'
        )
        lines.append(
            f'  <text class="pb-tick" x="{xp:.1f}" y="{pad_t + plot_h + 18}" text-anchor="middle" fill="#475569">{xv:.0f}s</text>'
        )

    # SLO line if applicable
    if slo_line is not None:
        slo_val, slo_text = slo_line
        if y_min <= slo_val <= y_max:
            yp = pad_t + plot_h - ((slo_val - y_min) / y_span) * plot_h
            lines.append(
                f'  <line class="pb-slo" x1="{pad_l}" y1="{yp:.1f}" x2="{pad_l + plot_w}" y2="{yp:.1f}"/>'
            )
            lines.append(
                f'  <text class="pb-slo-text" x="{pad_l + plot_w - 4}" y="{yp - 5:.1f}" text-anchor="end">{escape(slo_text)}</text>'
            )

    # Axes
    lines.extend(
        [
            f'  <line class="pb-axis" x1="{pad_l}" y1="{pad_t}" x2="{pad_l}" y2="{pad_t + plot_h}" stroke="#64748b"/>',
            f'  <line class="pb-axis" x1="{pad_l}" y1="{pad_t + plot_h}" x2="{pad_l + plot_w}" y2="{pad_t + plot_h}" stroke="#64748b"/>',
            f'  <text class="pb-label" x="{pad_l + plot_w / 2:.1f}" y="{height - 12}" text-anchor="middle" fill="#334155">Elapsed Time (seconds)</text>',
            f'  <text class="pb-label" x="18" y="{pad_t + plot_h / 2:.1f}" text-anchor="middle" transform="rotate(-90 18 {pad_t + plot_h / 2:.1f})" fill="#334155">{escape(y_label)}</text>',
        ]
    )

    # Data traces
    for tr in traces:
        segments = _build_polyline_paths(
            tr.t,
            tr.values,
            x_min=x_min,
            x_span=x_span,
            y_min=y_min,
            y_span=y_span,
            pad_l=pad_l,
            pad_t=pad_t,
            plot_w=plot_w,
            plot_h=plot_h,
        )
        dash = ' stroke-dasharray="5 3"' if tr.dashed else ""
        for pts in segments:
            if " " in pts:
                lines.append(
                    f'  <polyline fill="none" stroke="{escape(tr.color)}" stroke-width="{tr.width:.1f}" '
                    f'stroke-linecap="round" stroke-linejoin="round"{dash} points="{pts}"/>'
                )
            else:
                cx, cy = pts.split(",", 1)
                lines.append(
                    f'  <circle cx="{cx}" cy="{cy}" r="2.5" fill="{escape(tr.color)}"/>'
                )

    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def render_scenario_charts(
    summary: Mapping[str, Any],
    timeseries: Mapping[str, Any] | None,
    scenario: Mapping[str, Any],
) -> dict[str, str]:
    """Render the four deterministic SVG charts for one scenario.

    Returns a mapping from filename (e.g. ``plaintext-rps.svg``) to SVG text.
    """
    scen_name = str(scenario.get("name", "scenario"))
    scen_title = str(scenario.get("title") or scen_name)
    series_list = extract_scenario_series(summary, timeseries, scen_name)
    run_id = str(summary.get("run_id", ""))
    trial_note = (
        f"Run {run_id} · median trial shown"
        if int((summary.get("config") or {}).get("trials", 1) or 1) > 1
        else f"Run {run_id} · single trial"
    )

    load = scenario.get("load") if isinstance(scenario.get("load"), Mapping) else {}
    slo = load.get("slo") if isinstance(load.get("slo"), Mapping) else {}
    slo_p99 = slo.get("p99_ms")
    slo_line = (
        (float(slo_p99), f"SLO p99 <= {float(slo_p99):g} ms")
        if isinstance(slo_p99, (int, float)) and not isinstance(slo_p99, bool)
        else None
    )

    rps_traces = [
        _LineTrace(label=s.display_name, color=s.color, t=s.t, values=s.rps)
        for s in series_list
    ]
    lat_traces: list[_LineTrace] = []
    for s in series_list:
        lat_traces.append(
            _LineTrace(label=f"{s.display_name} p99", color=s.color, t=s.t, values=s.p99, width=2.2)
        )
        lat_traces.append(
            _LineTrace(
                label=f"{s.display_name} p50",
                color=s.color,
                t=s.t,
                values=s.p50,
                dashed=True,
                width=1.5,
            )
        )

    cpu_traces = [
        _LineTrace(label=s.display_name, color=s.color, t=s.t, values=s.cpu_total)
        for s in series_list
    ]
    mem_traces = [
        _LineTrace(label=s.display_name, color=s.color, t=s.t, values=s.mem_working_set)
        for s in series_list
    ]

    return {
        f"{scen_name}-rps.svg": _render_timeseries_svg(
            title=f"{scen_title} — Throughput (RPS)",
            subtitle=f"Successful requests per second (closed-loop stepped ramp) · {trial_note}",
            y_label="Throughput (req/s)",
            y_unit="rps",
            traces=rps_traces,
        ),
        f"{scen_name}-latency.svg": _render_timeseries_svg(
            title=f"{scen_title} — Request Latency (ms)",
            subtitle=f"p99 (solid) and p50 (dashed) over time · {trial_note}",
            y_label="Latency (ms)",
            y_unit="ms",
            traces=lat_traces,
            slo_line=slo_line,
        ),
        f"{scen_name}-cpu.svg": _render_timeseries_svg(
            title=f"{scen_title} — SUT Host CPU (%)",
            subtitle=f"Whole-host non-idle non-iowait CPU percentage · {trial_note}",
            y_label="CPU Utilization (%)",
            y_unit="pct",
            traces=cpu_traces,
            y_fixed_max=100.0,
        ),
        f"{scen_name}-memory.svg": _render_timeseries_svg(
            title=f"{scen_title} — SUT Working Set Memory (MB)",
            subtitle=f"Container cgroup working set memory (1 MB = 1,000,000 B) · {trial_note}",
            y_label="Memory (MB)",
            y_unit="mb",
            traces=mem_traces,
        ),
    }
