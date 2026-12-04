from __future__ import annotations

import xml.etree.ElementTree as ET

from helpers.reporting.charts_svg import render_scenario_charts, select_median_trial


def _sample_summary_and_ts() -> tuple[dict, dict]:
    summary = {
        "run_id": "20261203-140000-abc1234",
        "config": {"trials": 4},
        "candidates": [
            {"name": "cand-a", "display_name": "Alpha <1> & Co", "color": "#0d7674"},
            {"name": "cand-b", "display_name": "Beta", "color": "#d97706"},
        ],
        "scenarios": [
            {
                "name": "plaintext",
                "title": "Plaintext & Echo",
                "load": {"slo": {"p99_ms": 100}},
                "results": [
                    {
                        "candidate": "cand-a",
                        "trials": [
                            {"trial": 1, "kpis": {"max_rps_within_slo": 120}},
                            {"trial": 2, "kpis": {"max_rps_within_slo": 100}},
                            {"trial": 3, "kpis": {"max_rps_within_slo": 140}},
                            {"trial": 4, "kpis": {"max_rps_within_slo": 130}},
                        ],
                    },
                    {"candidate": "cand-b", "trials": [{"trial": 1, "kpis": {"max_rps_within_slo": 200}}]},
                ],
            }
        ],
    }
    ts = {
        "series": [
            {
                "scenario": "plaintext",
                "candidate": "cand-a",
                "trial": 1,
                "t": [0.0, 2.0, 4.0, 6.0],
                "stage": [0, 1, 1, 2],
                "clients": [100, 200, 200, 400],
                "rps": [1000.0, None, 2000.0, 2500.0],
                "latency_ms": {"p50": [1.0, None, 1.5, 2.0], "p99": [4.0, None, 6.0, 9.0]},
                "sut_cpu_pct": {"total": [25.0, None, 50.0, 75.0]},
                "sut_mem_mb": {"working_set": [30.0, 31.0, 32.0, 33.0]},
                "loadgen_cpu_pct": [10.0, 12.0, 15.0, 20.0],
            },
            {
                "scenario": "plaintext",
                "candidate": "cand-b",
                "trial": 1,
                "t": [0.0, 2.0, 4.0, 6.0],
                "stage": [0, 1, 1, 2],
                "clients": [100, 200, 200, 400],
                "rps": [1500.0, 2200.0, 2400.0, 3000.0],
                "latency_ms": {"p50": [0.8, 1.1, 1.2, 1.6], "p99": [3.0, 4.2, 4.8, 7.0]},
                "sut_cpu_pct": {"total": [20.0, 38.0, 44.0, 68.0]},
                "sut_mem_mb": {"working_set": [18.0, 19.0, 20.0, 21.0]},
                "loadgen_cpu_pct": [11.0, 13.0, 16.0, 21.0],
            },
        ]
    }
    return summary, ts


def test_select_median_trial_picks_lower_on_even_count() -> None:
    res = {
        "trials": [
            {"trial": 1, "kpis": {"max_rps_within_slo": 120}},
            {"trial": 2, "kpis": {"max_rps_within_slo": 100}},
            {"trial": 3, "kpis": {"max_rps_within_slo": 140}},
            {"trial": 4, "kpis": {"max_rps_within_slo": 130}},
        ]
    }
    # sorted: 100(t2), 120(t1), 130(t4), 140(t3) -> lower median is index 1 -> trial 1
    assert select_median_trial(res) == 1


def test_render_scenario_charts_valid_xml_deterministic_and_dark_mode() -> None:
    summary, ts = _sample_summary_and_ts()
    scen = summary["scenarios"][0]
    charts_a = render_scenario_charts(summary, ts, scen)
    charts_b = render_scenario_charts(summary, ts, scen)

    assert sorted(charts_a.keys()) == [
        "plaintext-cpu.svg",
        "plaintext-latency.svg",
        "plaintext-memory.svg",
        "plaintext-rps.svg",
    ]
    assert charts_a == charts_b

    for name, svg in charts_a.items():
        root = ET.fromstring(svg)
        assert root.tag.endswith("svg"), name
        assert "prefers-color-scheme: dark" in svg
        assert "Alpha &lt;1&gt; &amp; Co" in svg
        assert "Alpha <1>" not in svg


def test_render_scenario_charts_handles_empty_series() -> None:
    summary, _ = _sample_summary_and_ts()
    charts = render_scenario_charts(summary, {"series": []}, summary["scenarios"][0])
    for svg in charts.values():
        ET.fromstring(svg)
        assert "No time-series samples available." in svg


def test_latency_chart_slo_line_or_above_chart_subtitle() -> None:
    summary, ts = _sample_summary_and_ts()
    # max p99 is 9.0, SLO is 100 -> > 2.5x -> subtitle notes above chart
    far_charts = render_scenario_charts(summary, ts, summary["scenarios"][0])
    assert "(above chart)" in far_charts["plaintext-latency.svg"]

    # max p99 is 9.0, SLO is 15 -> <= 2.5x -> draws SLO line
    summary["scenarios"][0]["load"]["slo"]["p99_ms"] = 15
    near_charts = render_scenario_charts(summary, ts, summary["scenarios"][0])
    assert 'class="pb-slo"' in near_charts["plaintext-latency.svg"]
    assert "(above chart)" not in near_charts["plaintext-latency.svg"]
