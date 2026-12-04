"""Command-line interface for ./bench."""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path
from typing import Any

from helpers.common.errors import BenchError
from helpers.common.jsonio import dumps_json, read_json
from helpers.common.log import setup_logging
from helpers.runner.collect import (
    download_run_raw_files,
    has_complete_collected_cache,
    normalize_collected_run,
)
from helpers.runner.env import require_project, resolve_run_settings
from helpers.runner.git_ops import commit_registered_run
from helpers.runner.lifecycle import RunOptions, execute_run, load_gcp_provider
from helpers.runner.local import LocalProvider
from helpers.runner.plan import build_plan, format_plan
from helpers.runner.provider import DestroyRequest
from helpers.runner.results import finalize_run_outputs, register
from helpers.runner.scaffold import scaffold_benchmark
from helpers.runner.schema_utils import import_feature_module, open_runner_bus
from helpers.runner.validate import CheckResult, run_validate


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _load_mod(module_name: str, feature: str) -> Any:
    return import_feature_module(module_name, feature)


def _format_check(res: CheckResult) -> str:
    line = f"{res.status:<4}  {res.check_id:<32}  {res.file}: {res.message}"
    if res.hint and res.status in ("WARN", "FAIL"):
        line += f"\n      do: {res.hint}"
    return line


def _cmd_validate(args: argparse.Namespace, repo_root: Path) -> int:
    results, passed = run_validate(
        repo_root,
        slug=args.slug,
        validate_all=args.all,
        no_terraform=args.no_terraform,
    )
    for res in results:
        print(_format_check(res))
    return 0 if passed else 2


def _cmd_plan(args: argparse.Namespace, repo_root: Path) -> int:
    plan = build_plan(
        repo_root,
        args.slug,
        trials=args.trials,
        profile=args.profile,
        on_demand=args.on_demand,
        region=args.region,
    )
    print(dumps_json(plan, indent=2) if args.json else format_plan(plan))
    return 0


def _cmd_run(args: argparse.Namespace, repo_root: Path) -> int:
    opts = RunOptions(
        slug=args.slug,
        local=args.local,
        profile=args.profile,
        trials=args.trials,
        spot=args.spot,
        on_demand=args.on_demand,
        phase_infra=args.infra,
        phase_run=args.run,
        phase_destroy=args.destroy,
        phase_report=args.report,
        project=args.project,
        region=args.region,
        zones=args.zones,
        budget_usd=args.budget_usd,
        scenarios=tuple(args.scenario),
        candidates=tuple(args.candidate),
        keep_infra=args.keep_infra,
        allow_dirty=args.allow_dirty,
        no_commit=args.no_commit,
        push=args.push,
        yes=args.yes,
        verbose=args.verbose,
    )
    return execute_run(repo_root, opts)


def _cmd_destroy(args: argparse.Namespace, repo_root: Path) -> int:
    runs_dir = repo_root / ".bench_work" / "runs"
    if args.all:
        state_files = sorted(runs_dir.glob("*/run_state.json")) if runs_dir.is_dir() else []
        if not state_files:
            print("No active runs found under .bench_work/runs/.")
            return 0
    elif args.target:
        sf = runs_dir / args.target / "run_state.json"
        if not sf.is_file():
            raise BenchError(f"Run state not found for {args.target!r}: {sf}")
        state_files = [sf]
    else:
        raise BenchError("Specify <run_id> or --all.", hint="Example: ./bench destroy --all --yes")

    if not args.yes:
        if sys.stdin.isatty():
            reply = input(f"Destroy {len(state_files)} run(s)? Type 'yes' to continue: ").strip().lower()
            if reply != "yes":
                raise BenchError("Destroy cancelled.")
        else:
            raise BenchError(
                "Refusing to destroy non-interactively without --yes.",
                hint="Re-run with --yes to confirm destruction.",
            )

    rc = 0
    for sf in state_files:
        state = read_json(sf)
        rid = str(state["run_id"])
        wdir = Path(str(state["work_dir"]))
        prov_name = str(state.get("provider") or "gcp")
        provider = LocalProvider() if prov_name == "local" else load_gcp_provider()
        log = setup_logging(verbose=args.verbose, log_file=wdir / "logs" / "destroy.log")
        res = provider.destroy(
            DestroyRequest(
                repo_root=repo_root,
                run_id=rid,
                work_dir=wdir,
                project=state.get("project"),
                region=state.get("region"),
                zone=state.get("zone"),
                assume_yes=args.yes,
                verbose=args.verbose,
                log=log,
            )
        )
        if not res.ok:
            if res.leftovers:
                for item in res.leftovers:
                    print(f"leftover: {item.kind} {item.name} ({item.location})", file=sys.stderr)
                rc = max(rc, 3)
            else:
                print(f"error: destroy failed for {rid}: {res.error}", file=sys.stderr)
                rc = max(rc, 1)
        else:
            print(f"destroyed: {rid} ({len(res.destroyed)} resource(s))")
    return rc


def _cmd_sweep(args: argparse.Namespace, repo_root: Path) -> int:
    settings = resolve_run_settings(repo_root, project_flag=args.project)
    project = require_project(settings)
    gcp = _load_mod("helpers.runner.gcp", "sweep")
    res = gcp.sweep_project(project, delete=args.yes)
    for item in res.found:
        desc = item.describe() if hasattr(item, "describe") else str(item)
        print(f"found: {desc}")
    for item in res.deleted:
        desc = item.describe() if hasattr(item, "describe") else str(item)
        print(f"deleted: {desc}")
    for err in res.errors:
        print(f"error: {err}", file=sys.stderr)
    if res.errors:
        return 1
    if not res.clean:
        return 3
    print("clean: no perfbench leftovers found.")
    return 0


def _cmd_collect(args: argparse.Namespace, repo_root: Path) -> int:
    work_dir = repo_root / ".bench_work" / "runs" / args.run_id
    sf = work_dir / "run_state.json"
    jf = work_dir / "job.json"
    if not jf.is_file():
        raise BenchError(f"Missing job.json under {work_dir}")
    job = read_json(jf)
    state = read_json(sf) if sf.is_file() else {}
    has_cache = has_complete_collected_cache(job, work_dir)
    if not sf.is_file() and not has_cache:
        raise BenchError(
            f"Missing run_state.json and complete raw cache under {work_dir}",
            hint=f"Ensure raw outputs exist under {work_dir / 'collected'} before retrying.",
        )

    bus_url = str(state.get("bus_url") or "")
    if not args.from_disk and bus_url:
        try:
            bus = open_runner_bus(bus_url)
            download_run_raw_files(bus, job, work_dir)
        except BenchError as exc:
            if not has_complete_collected_cache(job, work_dir):
                raise
            print(
                f"note: bus unavailable ({exc.message}); using raw files in {work_dir / 'collected'}.",
                file=sys.stderr,
            )
    elif not has_cache:
        raise BenchError(
            f"Complete raw cache not found under {work_dir / 'collected'}",
            hint="Cannot collect from disk without all trial markers and unit raw outputs.",
        )

    collected = normalize_collected_run(job, work_dir)
    region = str(state.get("region") or ("local" if job["provider"] == "local" else "us-central1"))
    zone = str(state.get("zone") or ("local" if job["provider"] == "local" else ""))
    provisioning = str(state.get("provisioning") or job["provider"])
    summary, timeseries, out_dir = finalize_run_outputs(
        repo_root,
        job,
        collected,
        work_dir,
        environment={
            "provider": job["provider"],
            "region": region,
            "zone": zone,
            "provisioning": provisioning,
            "preemptions": int(state.get("preemptions") or 0),
            "epochs": collected.epochs,
        },
        render_reports=(job["provider"] == "local"),
    )
    print(f"collected: {out_dir}")
    if job["provider"] == "gcp" and job["profile"] == "full" and not job["git"]["dirty"]:
        reg_dir = register(repo_root, job, summary, timeseries, refresh_reports=True)
        print(f"registered: {reg_dir}")
        if not args.no_commit:
            sha = commit_registered_run(
                repo_root,
                str(job["benchmark"]["slug"]),
                str(job["run_id"]),
                push=bool(args.push),
            )
            print(f"committed: {sha[:8]}")
    return 0


def _cmd_report(args: argparse.Namespace, repo_root: Path) -> int:
    derive = _load_mod("helpers.reporting.derive", "report")
    res = derive.refresh(repo_root, check=args.check, slug=args.slug, run_id=args.run)
    if args.check:
        if not res.ok:
            for p in res.stale:
                print(f"stale: {p}", file=sys.stderr)
            return 1
        print(f"ok: {res.checked} derived artifact(s) up to date.")
        return 0
    print(f"refreshed: {len(res.written)} updated, {res.checked} checked.")
    return 0


def _cmd_site(args: argparse.Namespace, repo_root: Path) -> int:
    site = _load_mod("helpers.reporting.site_builder", "site")
    root = repo_root if args.root == "." else Path(args.root)
    out = Path(args.out) if Path(args.out).is_absolute() else (root / args.out)
    built = site.build_site(root, out)
    print(f"site: {built}")
    if args.serve:
        site.serve_site(built)
    return 0


def _cmd_pricing(args: argparse.Namespace, repo_root: Path) -> int:
    if args.pricing_cmd == "update":
        gcp = _load_mod("helpers.runner.gcp", "pricing update")
        path = gcp.update_pricing_snapshot(repo_root=repo_root)
        print(f"updated: {path}")
        return 0
    raise BenchError(f"Unknown pricing command {args.pricing_cmd!r}")


def _cmd_new(args: argparse.Namespace, repo_root: Path) -> int:
    created = scaffold_benchmark(repo_root, args.slug)
    for p in created:
        print(f"created: {p.relative_to(repo_root)}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="./bench",
        description="Reproducible backend and systems benchmark runner.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="Validate benchmark manifests, specs, and Terraform.")
    p_val.add_argument("slug", nargs="?", help="Benchmark slug to validate")
    p_val.add_argument("--all", action="store_true", help="Validate all benchmarks")
    p_val.add_argument("--no-terraform", action="store_true", help="Skip terraform validate")
    p_val.add_argument("-v", "--verbose", action="store_true", help="Verbose output")

    p_plan = sub.add_parser("plan", help="Show units, duration, and cost estimate (no cloud calls).")
    p_plan.add_argument("slug", help="Benchmark slug")
    p_plan.add_argument("--trials", type=int, default=1, help="Number of trials")
    p_plan.add_argument("--profile", choices=("full", "smoke"), default="full", help="Load profile")
    p_plan.add_argument("--on-demand", action="store_true", help="Estimate on-demand pricing")
    p_plan.add_argument("--region", default="us-central1", help="GCP region for pricing")
    p_plan.add_argument("--json", action="store_true", help="Emit JSON output")
    p_plan.add_argument("-v", "--verbose", action="store_true", help="Verbose output")

    p_run = sub.add_parser("run", help="Run a benchmark locally or on GCP.")
    p_run.add_argument("slug", help="Benchmark slug")
    p_run.add_argument("--local", action="store_true", help="Run locally in containers (defaults to smoke)")
    p_run.add_argument("--profile", choices=("full", "smoke"), default=None)
    p_run.add_argument("--trials", type=int, default=1)
    p_run.add_argument("--spot", action="store_true")
    p_run.add_argument("--on-demand", action="store_true")
    p_run.add_argument("--infra", action="store_true")
    p_run.add_argument("--run", action="store_true")
    p_run.add_argument("--destroy", action="store_true")
    p_run.add_argument("--report", action="store_true")
    p_run.add_argument("--project")
    p_run.add_argument("--region")
    p_run.add_argument("--zones")
    p_run.add_argument("--budget-usd", type=float)
    p_run.add_argument("--scenario", action="append", default=[])
    p_run.add_argument("--candidate", action="append", default=[])
    p_run.add_argument("--keep-infra", action="store_true")
    p_run.add_argument("--allow-dirty", action="store_true")
    p_run.add_argument("--no-commit", action="store_true")
    p_run.add_argument("--push", action="store_true")
    p_run.add_argument("--yes", action="store_true")
    p_run.add_argument("-v", "--verbose", action="store_true")

    p_dest = sub.add_parser("destroy", help="Destroy run infrastructure and audit leftovers.")
    p_dest.add_argument("target", nargs="?", help="Run ID to destroy")
    p_dest.add_argument("--all", action="store_true")
    p_dest.add_argument("--yes", action="store_true")
    p_dest.add_argument("-v", "--verbose", action="store_true")

    p_sweep = sub.add_parser("sweep", help="Find and optionally delete leftover GCP resources.")
    p_sweep.add_argument("--project")
    p_sweep.add_argument("--yes", action="store_true")
    p_sweep.add_argument("-v", "--verbose", action="store_true")

    p_col = sub.add_parser("collect", help="Fetch or re-normalize run results from bus or collected cache.")
    p_col.add_argument("run_id")
    p_col.add_argument("--from-disk", action="store_true", help="Normalize from local collected/ cache only")
    p_col.add_argument("--no-commit", action="store_true", help="Skip automatic git commit after registration")
    p_col.add_argument("--push", action="store_true", help="Push registered commit to remote")
    p_col.add_argument("-v", "--verbose", action="store_true")

    p_rep = sub.add_parser("report", help="Regenerate or check derived reports, charts, and index.")
    p_rep.add_argument("slug", nargs="?")
    p_rep.add_argument("--run")
    p_rep.add_argument("--check", action="store_true")
    p_rep.add_argument("-v", "--verbose", action="store_true")

    p_site = sub.add_parser("site", help="Build (and optionally serve) the static ECharts site.")
    p_site.add_argument("--out", default="_site")
    p_site.add_argument("--root", default=".")
    p_site.add_argument("--serve", action="store_true")
    p_site.add_argument("-v", "--verbose", action="store_true")

    p_price = sub.add_parser("pricing", help="Manage GCP pricing snapshots.")
    price_sub = p_price.add_subparsers(dest="pricing_cmd", required=True)
    p_price_up = price_sub.add_parser("update", help="Capture updated GCP pricing snapshot.")
    p_price_up.add_argument("-v", "--verbose", action="store_true")

    p_new = sub.add_parser("new", help="Scaffold a new benchmark and spec.")
    p_new.add_argument("slug")
    p_new.add_argument("-v", "--verbose", action="store_true")

    return parser


_DISPATCH = {
    "validate": _cmd_validate,
    "plan": _cmd_plan,
    "run": _cmd_run,
    "destroy": _cmd_destroy,
    "sweep": _cmd_sweep,
    "collect": _cmd_collect,
    "report": _cmd_report,
    "site": _cmd_site,
    "pricing": _cmd_pricing,
    "new": _cmd_new,
}


def main(argv: list[str] | None = None, *, repo_root: Path | None = None) -> int:
    """Entry point for ./bench."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    verbose = bool(getattr(args, "verbose", False))
    root = repo_root or _repo_root()

    try:
        handler = _DISPATCH[args.command]
        return handler(args, root)
    except BenchError as exc:
        if verbose:
            traceback.print_exc()
        for line in exc.format_lines():
            print(line, file=sys.stderr)
        return exc.exit_code
    except Exception as exc:
        if verbose:
            traceback.print_exc()
        else:
            print(f"error: unexpected internal error ({type(exc).__name__}): {exc}", file=sys.stderr)
            print("hint: Re-run with -v for full traceback.", file=sys.stderr)
        return 1
