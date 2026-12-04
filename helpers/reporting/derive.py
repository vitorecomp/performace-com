"""Regenerate all derived reporting artifacts deterministically."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from helpers.reporting.charts_svg import render_scenario_charts
from helpers.reporting.markdown import (
    _collect_all_warnings,
    render_benchmark_results_block,
    render_catalog_block,
    render_run_report,
    replace_marked_block,
)


@dataclass(frozen=True)
class RefreshResult:
    """Outcome of derive.refresh(root, check=...)."""

    stale: list[Path]
    written: list[Path]
    checked: int

    @property
    def ok(self) -> bool:
        return len(self.stale) == 0


def _json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _is_registered_run(summary: Mapping[str, Any]) -> bool:
    """Return True iff the run satisfies contract 11 registration rules."""
    if summary.get("profile") != "full":
        return False
    env = summary.get("environment")
    if not isinstance(env, Mapping) or env.get("provider") != "gcp":
        return False
    git_info = summary.get("git")
    if isinstance(git_info, Mapping) and git_info.get("dirty"):
        return False
    return True


def _load_manifest(bm_dir: Path) -> dict[str, Any]:
    manifest_path = bm_dir / "benchmark.yaml"
    if not manifest_path.is_file():
        return {}
    loaded = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _build_index_run_entry(slug: str, summary: Mapping[str, Any]) -> dict[str, Any]:
    run_id = str(summary.get("run_id", ""))
    env = summary.get("environment") if isinstance(summary.get("environment"), Mapping) else {}
    hosts = env.get("hosts") if isinstance(env.get("hosts"), Mapping) else {}
    sut_host = hosts.get("sut") if isinstance(hosts.get("sut"), Mapping) else {}
    lg_host = hosts.get("loadgen") if isinstance(hosts.get("loadgen"), Mapping) else {}
    cfg = summary.get("config") if isinstance(summary.get("config"), Mapping) else {}
    validity = summary.get("validity") if isinstance(summary.get("validity"), Mapping) else {}

    headline: list[dict[str, Any]] = []
    for scen in summary.get("scenarios", []):
        if not isinstance(scen, Mapping):
            continue
        verdict = scen.get("verdict") if isinstance(scen.get("verdict"), Mapping) else {}
        values: dict[str, float | None] = {}
        for res in scen.get("results", []):
            if not isinstance(res, Mapping):
                continue
            cname = str(res.get("candidate", ""))
            kpis = res.get("kpis") if isinstance(res.get("kpis"), Mapping) else {}
            val = kpis.get("max_rps_within_slo")
            if cname:
                values[cname] = (
                    float(val)
                    if isinstance(val, (int, float)) and not isinstance(val, bool)
                    else None
                )
        margin = verdict.get("margin_pct")
        headline.append(
            {
                "scenario": str(scen.get("name", "")),
                "title": str(scen.get("title") or scen.get("name", "")),
                "metric": str(verdict.get("metric") or "max_rps_within_slo"),
                "values": values,
                "leader": verdict.get("leader"),
                "margin_pct": (
                    float(margin)
                    if isinstance(margin, (int, float)) and not isinstance(margin, bool)
                    else None
                ),
                "conclusive": bool(verdict.get("conclusive", False)),
            }
        )

    warnings_list = _collect_all_warnings(summary)
    return {
        "run_id": run_id,
        "started_at": str(summary.get("started_at", "")),
        "path": f"benchmarks/{slug}/results/{run_id}",
        "environment": {
            "provider": str(env.get("provider", "")),
            "region": str(env.get("region", "")),
            "zone": str(env.get("zone", "")),
            "provisioning": str(env.get("provisioning", "")),
            "sut_machine_type": str(sut_host.get("machine_type", "")),
            "loadgen_machine_type": str(lg_host.get("machine_type", "")),
        },
        "trials": int(cfg.get("trials", 1) or 1),
        "valid": bool(validity.get("ok", True)),
        "warnings": len(warnings_list),
        "headline": headline,
    }


def _discover_benchmarks(root: Path) -> list[tuple[str, Path, dict[str, Any]]]:
    bm_root = root / "benchmarks"
    if not bm_root.is_dir():
        return []
    found: list[tuple[str, Path, dict[str, Any]]] = []
    for entry in sorted(bm_root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        manifest = _load_manifest(entry)
        if not manifest and not (entry / "results").is_dir():
            continue
        slug = str(manifest.get("slug") or entry.name)
        found.append((slug, entry, manifest))
    found.sort(key=lambda item: item[0])
    return found


def _load_registered_runs(bm_dir: Path) -> list[tuple[str, Path, dict[str, Any]]]:
    results_dir = bm_dir / "results"
    if not results_dir.is_dir():
        return []
    runs: list[tuple[str, Path, dict[str, Any]]] = []
    for run_dir in sorted(results_dir.iterdir(), key=lambda p: p.name):
        if not run_dir.is_dir():
            continue
        summary_path = run_dir / "summary.json"
        if not summary_path.is_file():
            continue
        summary = _load_json(summary_path)
        if not isinstance(summary, dict) or not _is_registered_run(summary):
            continue
        run_id = str(summary.get("run_id") or run_dir.name)
        runs.append((run_id, run_dir, summary))
    runs.sort(key=lambda r: (str(r[2].get("started_at", "")), r[0]), reverse=True)
    return runs


def _candidates_for_index(
    manifest: Mapping[str, Any],
    latest_summary: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    raw = manifest.get("candidates")
    if not isinstance(raw, list) or not raw:
        raw = latest_summary.get("candidates", []) if isinstance(latest_summary, Mapping) else []
    out: list[dict[str, Any]] = []
    for cand in raw:
        if not isinstance(cand, Mapping) or not cand.get("name"):
            continue
        out.append(
            {
                "name": str(cand["name"]),
                "display_name": str(cand.get("display_name") or cand["name"]),
                "color": cand.get("color"),
            }
        )
    return out


def _sync_file(
    target: Path,
    expected: bytes,
    *,
    check: bool,
    stale: list[Path],
    written: list[Path],
) -> None:
    current = target.read_bytes() if target.is_file() else None
    if current == expected:
        return
    stale.append(target)
    if not check:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(expected)
        written.append(target)


def build_index(root: Path | str) -> dict[str, Any]:
    """Compute the catalog index dict (contract 11.3) in memory without writing files."""
    repo_root = Path(root).resolve()
    index_benchmarks: list[dict[str, Any]] = []
    for bm_slug, bm_dir, manifest in _discover_benchmarks(repo_root):
        runs = _load_registered_runs(bm_dir)
        latest_summary = runs[0][2] if runs else None
        bm_meta_source: Mapping[str, Any] = (
            manifest
            if manifest
            else (latest_summary.get("benchmark", {}) if isinstance(latest_summary, Mapping) else {})
        )
        index_benchmarks.append(
            {
                "slug": bm_slug,
                "title": str(bm_meta_source.get("title") or bm_slug),
                "summary": str(bm_meta_source.get("summary") or ""),
                "question": str(bm_meta_source.get("question") or ""),
                "tags": list(bm_meta_source.get("tags") or []),
                "path": f"benchmarks/{bm_slug}",
                "spec": f"specs/{bm_slug}.md",
                "candidates": _candidates_for_index(manifest, latest_summary),
                "latest_run": runs[0][0] if runs else None,
                "runs": [_build_index_run_entry(bm_slug, s) for _, _, s in runs],
            }
        )
    return {
        "schema_version": 1,
        "benchmarks": index_benchmarks,
    }


def refresh(
    root: Path | str,
    *,
    check: bool = False,
    slug: str | None = None,
    run_id: str | None = None,
) -> RefreshResult:
    """Regenerate all derived files under root, or check whether any are stale."""
    repo_root = Path(root).resolve()
    stale: list[Path] = []
    written: list[Path] = []
    checked = 0

    benchmarks = _discover_benchmarks(repo_root)
    index_benchmarks: list[dict[str, Any]] = []

    for bm_slug, bm_dir, manifest in benchmarks:
        runs = _load_registered_runs(bm_dir)
        latest_summary = runs[0][2] if runs else None
        in_scope_slug = slug is None or bm_slug == slug

        # Derived artifacts per registered run
        for rid, run_dir, summary in runs:
            if not in_scope_slug:
                continue
            if run_id is not None and rid != run_id:
                continue
            ts_path = run_dir / "timeseries.json"
            timeseries = _load_json(ts_path) if ts_path.is_file() else None

            report_bytes = render_run_report(summary).encode("utf-8")
            checked += 1
            _sync_file(run_dir / "report.md", report_bytes, check=check, stale=stale, written=written)

            charts_dir = run_dir / "charts"
            for scen in summary.get("scenarios", []):
                if not isinstance(scen, Mapping):
                    continue
                svgs = render_scenario_charts(summary, timeseries, scen)
                for fname, svg_text in sorted(svgs.items()):
                    checked += 1
                    _sync_file(
                        charts_dir / fname,
                        svg_text.encode("utf-8"),
                        check=check,
                        stale=stale,
                        written=written,
                    )

        # latest.json (only when at least one registered run exists)
        if in_scope_slug and runs:
            latest_bytes = _json_bytes({"run_id": runs[0][0]})
            checked += 1
            _sync_file(
                bm_dir / "results" / "latest.json",
                latest_bytes,
                check=check,
                stale=stale,
                written=written,
            )

        bm_meta_source: Mapping[str, Any] = (
            manifest
            if manifest
            else (latest_summary.get("benchmark", {}) if isinstance(latest_summary, Mapping) else {})
        )
        bm_entry = {
            "slug": bm_slug,
            "title": str(bm_meta_source.get("title") or bm_slug),
            "summary": str(bm_meta_source.get("summary") or ""),
            "question": str(bm_meta_source.get("question") or ""),
            "tags": list(bm_meta_source.get("tags") or []),
            "path": f"benchmarks/{bm_slug}",
            "spec": f"specs/{bm_slug}.md",
            "candidates": _candidates_for_index(manifest, latest_summary),
            "latest_run": runs[0][0] if runs else None,
            "runs": [_build_index_run_entry(bm_slug, s) for _, _, s in runs],
        }
        index_benchmarks.append(bm_entry)

        # benchmarks/<slug>/README.md results block
        if in_scope_slug:
            bm_readme = bm_dir / "README.md"
            if bm_readme.is_file():
                orig_text = bm_readme.read_text(encoding="utf-8")
                block = render_benchmark_results_block(bm_entry, latest_summary)
                updated_text = replace_marked_block(orig_text, "results", block)
                if updated_text is not None:
                    checked += 1
                    _sync_file(
                        bm_readme,
                        updated_text.encode("utf-8"),
                        check=check,
                        stale=stale,
                        written=written,
                    )

    index_data: dict[str, Any] = {
        "schema_version": 1,
        "benchmarks": index_benchmarks,
    }
    checked += 1
    _sync_file(
        repo_root / "results" / "index.json",
        _json_bytes(index_data),
        check=check,
        stale=stale,
        written=written,
    )

    root_readme = repo_root / "README.md"
    if root_readme.is_file():
        orig_root = root_readme.read_text(encoding="utf-8")
        catalog_block = render_catalog_block(index_data)
        updated_root = replace_marked_block(orig_root, "catalog", catalog_block)
        if updated_root is not None:
            checked += 1
            _sync_file(
                root_readme,
                updated_root.encode("utf-8"),
                check=check,
                stale=stale,
                written=written,
            )

    return RefreshResult(stale=stale, written=written, checked=checked)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh or check derived benchmark reports.")
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root path")
    parser.add_argument("--slug", default=None, help="Limit to one benchmark slug")
    parser.add_argument("--run", dest="run_id", default=None, help="Limit to one run ID")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Do not write files; exit 1 if any derived file is stale",
    )
    args = parser.parse_args(argv)
    res = refresh(args.root, check=args.check, slug=args.slug, run_id=args.run_id)
    if args.check:
        if not res.ok:
            for p in res.stale:
                print(f"stale: {p}", file=sys.stderr)
            return 1
        print(f"ok: {res.checked} derived artifact(s) up to date.")
        return 0
    print(f"refreshed: {len(res.written)} updated, {res.checked} checked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
