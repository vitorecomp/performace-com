from __future__ import annotations

import json
import shutil
from pathlib import Path

from helpers.reporting.derive import refresh

SITE_ROOT = Path(__file__).resolve().parent / "site_root"


def test_synthetic_site_root_is_clean_and_up_to_date() -> None:
    res = refresh(SITE_ROOT, check=True)
    assert res.ok, f"Stale files in synthetic root: {res.stale}"
    assert res.checked > 0


def test_refresh_idempotent_and_detects_staleness(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(SITE_ROOT, repo)

    # First refresh: nothing stale
    first = refresh(repo, check=False)
    assert first.written == []

    # Second refresh: identical bytes
    second = refresh(repo, check=False)
    assert second.written == []
    assert refresh(repo, check=True).ok

    # Corrupt a chart, report.md, index.json, and README
    chart = next((repo / "benchmarks" / "synthetic-http-bench" / "results").glob("*/charts/*.svg"))
    chart.write_text("stale", encoding="utf-8")
    (repo / "results" / "index.json").unlink()
    readme = repo / "README.md"
    readme.write_text(readme.read_text(encoding="utf-8") + "\n<!-- tail -->\n", encoding="utf-8")
    # Also mutate inside catalog block
    text = readme.read_text(encoding="utf-8").replace("No cloud runs yet", "STALE")
    readme.write_text(text, encoding="utf-8")

    chk = refresh(repo, check=True)
    assert not chk.ok
    assert chart in chk.stale
    assert (repo / "results" / "index.json") in chk.stale
    assert readme in chk.stale
    # check=True must not write files
    assert chart.read_text(encoding="utf-8") == "stale"
    assert not (repo / "results" / "index.json").exists()

    # refresh restores everything and preserves hand-written tail
    fixed = refresh(repo, check=False)
    assert not fixed.ok is False or len(fixed.written) >= 3
    assert refresh(repo, check=True).ok
    assert "<!-- tail -->" in readme.read_text(encoding="utf-8")


def test_derive_excludes_local_and_smoke_runs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(SITE_ROOT, repo)

    bogus_dir = repo / "benchmarks" / "synthetic-http-bench" / "results" / "20261204-010101-local99"
    bogus_dir.mkdir(parents=True)
    sample_summary = json.loads(
        (repo / "benchmarks" / "synthetic-http-bench" / "results" / "20261202-120000-2222222" / "summary.json").read_text(encoding="utf-8")
    )
    sample_summary["run_id"] = "20261204-010101-local99"
    sample_summary["started_at"] = "2026-12-04T01:01:01Z"
    sample_summary["environment"]["provider"] = "local"
    (bogus_dir / "summary.json").write_text(json.dumps(sample_summary), encoding="utf-8")

    refresh(repo, check=False)
    index_data = json.loads((repo / "results" / "index.json").read_text(encoding="utf-8"))
    http_bm = next(b for b in index_data["benchmarks"] if b["slug"] == "synthetic-http-bench")
    run_ids = [r["run_id"] for r in http_bm["runs"]]
    assert "20261204-010101-local99" not in run_ids
    assert http_bm["latest_run"] == "20261203-140000-3333333"
