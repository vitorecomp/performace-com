from __future__ import annotations

from helpers.reporting.markdown import (
    render_benchmark_results_block,
    render_catalog_block,
    render_run_report,
    replace_marked_block,
)


def _minimal_summary(*, trials: int, conclusive: bool, leader: str | None) -> dict:
    return {
        "schema_version": 1,
        "run_id": "20261203-140000-abc1234",
        "profile": "full",
        "benchmark": {
            "slug": "demo",
            "title": "Demo Benchmark",
            "question": "Which candidate sustains more RPS?",
        },
        "started_at": "2026-12-03T14:00:00Z",
        "finished_at": "2026-12-03T14:05:00Z",
        "git": {"commit": "abc1234def567890", "dirty": False},
        "environment": {
            "provider": "gcp",
            "region": "us-central1",
            "zone": "us-central1-a",
            "provisioning": "spot",
            "epochs": 1,
            "preemptions": 0,
            "hosts": {
                "sut": {"machine_type": "c4-standard-4", "vcpus": 4, "memory_mb": 15360},
                "loadgen": {"machine_type": "c4-standard-16", "vcpus": 16, "memory_mb": 61440},
            },
        },
        "pricing": {
            "snapshot": "helpers/infra/pricing/gcp-2026-12-03.json",
            "currency": "USD",
            "region": "us-central1",
            "sut_usd_per_hour": {"on_demand": 0.2, "spot": 0.06},
            "run_cost_estimate_usd": 0.02,
            "basis": "compute list price, disks and network not included",
        },
        "config": {"trials": trials},
        "candidates": [
            {"name": "cand-a", "display_name": "Candidate A", "language": "Rust", "framework": "Actix"},
            {"name": "cand-b", "display_name": "Candidate B", "language": "Zig", "framework": "zzz"},
        ],
        "parity": [{"id": "concurrency", "aspect": "Workers", "same": "4"}],
        "scenarios": [
            {
                "name": "plaintext",
                "title": "Plaintext",
                "load": {"driver": "ramp-http", "think_time_ms": 10, "slo": {"p99_ms": 100, "max_error_rate": 0.001}},
                "results": [
                    {"candidate": "cand-a", "kpis": {"max_rps_within_slo": 50000, "peak_rps": 52000}, "stages": [], "validity": {"ok": True, "warnings": []}},
                    {"candidate": "cand-b", "kpis": {"max_rps_within_slo": 52000, "peak_rps": 53000}, "stages": [], "validity": {"ok": True, "warnings": []}},
                ],
                "verdict": {
                    "metric": "max_rps_within_slo",
                    "leader": leader,
                    "margin_pct": 4.0 if not conclusive else 22.0,
                    "conclusive": conclusive,
                    "note": "Margin 4.0% is below 10%." if not conclusive else "Margin 22.0% >= 10%.",
                },
            }
        ],
        "validity": {"ok": True, "warnings": []},
    }


def test_inconclusive_verdict_never_calls_candidate_faster() -> None:
    summary = _minimal_summary(trials=1, conclusive=False, leader=None)
    md = render_run_report(summary)
    assert "Inconclusive" in md
    assert "faster" not in md.lower()
    assert "single trial — measures no run-to-run variation" in md
    assert "closed-loop" in md.lower()


def test_conclusive_verdict_names_leader_and_margin() -> None:
    summary = _minimal_summary(trials=3, conclusive=True, leader="cand-b")
    md = render_run_report(summary)
    assert "Conclusive" in md
    assert "Candidate B" in md
    assert "faster by **22.0%**" in md


def test_scoped_warnings_name_scenario_and_candidate() -> None:
    summary = _minimal_summary(trials=1, conclusive=False, leader=None)
    summary["scenarios"][0]["results"][1]["validity"]["warnings"] = ["not_saturated"]
    summary["validity"]["warnings"] = ["not_saturated"]
    md = render_run_report(summary)
    assert "**Plaintext (Candidate B)** — `not_saturated`:" in md


def test_local_smoke_report_opens_with_disclaimer() -> None:
    summary = _minimal_summary(trials=1, conclusive=False, leader=None)
    summary["profile"] = "smoke"
    summary["environment"]["provider"] = "local"
    md = render_run_report(summary)
    lines = md.splitlines()
    assert lines[0].startswith("# Demo Benchmark")
    assert "local smoke run" in lines[2].lower()
    assert "say nothing about the candidates" in lines[2].lower()


def test_verdict_text_does_not_repeat_inconclusive_or_single_trial() -> None:
    summary = _minimal_summary(trials=1, conclusive=False, leader=None)
    summary["scenarios"][0]["verdict"]["note"] = (
        "Inconclusive: rust-actix did not reach saturation (1 trial measures no run-to-run variation)."
    )
    md = render_run_report(summary)
    verdict_lines = [ln for ln in md.splitlines() if ln.startswith("**Inconclusive:**")]
    assert len(verdict_lines) == 1
    assert "Inconclusive: Inconclusive:" not in verdict_lines[0]
    assert verdict_lines[0].lower().count("run-to-run variation") == 1


def test_empty_state_catalog_and_benchmark_readme() -> None:
    index_data = {
        "schema_version": 1,
        "benchmarks": [
            {
                "slug": "empty-bench",
                "title": "Empty Bench",
                "candidates": [{"name": "a", "display_name": "A"}],
                "latest_run": None,
                "runs": [],
            }
        ],
    }
    cat = render_catalog_block(index_data)
    assert "No registered cloud benchmark runs exist yet" in cat
    assert "No cloud runs yet" in cat

    res = render_benchmark_results_block(index_data["benchmarks"][0], None)
    assert "No registered cloud benchmark runs exist yet" in res


def test_replace_marked_block_preserves_surrounding_text() -> None:
    orig = "# Title\n\nIntro\n\n<!-- perfbench:begin catalog -->\nold\n<!-- perfbench:end catalog -->\n\nFooter\n"
    updated = replace_marked_block(orig, "catalog", "new content")
    assert updated == "# Title\n\nIntro\n\n<!-- perfbench:begin catalog -->\nnew content\n<!-- perfbench:end catalog -->\n\nFooter\n"
    assert replace_marked_block(orig, "missing", "x") is None
