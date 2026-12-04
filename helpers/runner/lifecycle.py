"""Full benchmark lifecycle orchestration with guaranteed destroy on exit/signals."""

from __future__ import annotations

import inspect
import logging
import signal
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from helpers.common.bus import Bus
from helpers.common.errors import BenchError, ValidationError
from helpers.common.ids import run_id as make_run_id
from helpers.common.jsonio import read_json, write_json
from helpers.common.log import setup_logging
from helpers.runner.bundle import build_bundle, verify_smoke_record, write_smoke_record
from helpers.runner.collect import collect_from_bus, download_bus_diagnostics
from helpers.runner.env import RunSettings, require_project, resolve_run_settings
from helpers.runner.git_ops import commit_registered_run, get_git_info
from helpers.runner.local import LocalProvider
from helpers.runner.manifest import load_benchmark_manifest, load_scenarios_manifest, resolve_job
from helpers.runner.plan import BOOT_AND_BUILD_ALLOWANCE_S
from helpers.runner.provider import (
    DestroyRequest,
    DestroyResult,
    DiagnosticsRequest,
    HostInstance,
    PreflightRequest,
    PreflightResult,
    Provider,
    ProvisionRequest,
    ProvisionResult,
    SuperviseRequest,
    SuperviseResult,
)
from helpers.runner.results import finalize_run_outputs, register
from helpers.runner.schema_utils import import_feature_module, open_runner_bus
from helpers.runner.validate import run_validate


class _InterruptedBySignal(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(f"Interrupted by signal {signum}")
        self.signum = signum


@dataclass(frozen=True)
class RunOptions:
    """Normalized CLI options for `./bench run`."""

    slug: str
    local: bool = False
    profile: str | None = None
    trials: int = 1
    spot: bool = False
    on_demand: bool = False
    phase_infra: bool = False
    phase_run: bool = False
    phase_destroy: bool = False
    phase_report: bool = False
    project: str | None = None
    region: str | None = None
    zones: str | None = None
    budget_usd: float | None = None
    scenarios: tuple[str, ...] = ()
    candidates: tuple[str, ...] = ()
    keep_infra: bool = False
    allow_dirty: bool = False
    no_commit: bool = False
    push: bool = False
    yes: bool = False
    verbose: bool = False


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_gcp_provider() -> Provider:
    """Dynamically load GcpProvider from helpers.runner.gcp."""
    mod = import_feature_module(
        "helpers.runner.gcp",
        "gcp",
        missing_self_hint="Use --local or ensure helpers/runner/gcp is present.",
    )
    try:
        cls = getattr(mod, "GcpProvider")
    except AttributeError as exc:
        raise BenchError(
            f"Missing GcpProvider in 'helpers.runner.gcp': {exc}.",
            hint="Use --local or ensure helpers/runner/gcp defines GcpProvider.",
        ) from exc
    return cls()


def format_gcp_confirmation(
    job: dict[str, Any],
    preflight: PreflightResult,
    settings: RunSettings,
) -> str:
    """Render the mandatory pre-creation GCP summary."""
    hosts = job.get("topology", {}).get("hosts", {})
    machines = ", ".join(f"{role}={info['machine_type']}" for role, info in hosts.items())
    zones_str = ", ".join(preflight.zones) if preflight.zones else "auto-discover"
    allowance_s = float(preflight.notes.get("boot_and_build_allowance_s") or BOOT_AND_BUILD_ALLOWANCE_S)
    allowance_min = allowance_s / 60.0
    if preflight.estimated_cost_usd is not None:
        cost_str = (
            f"${preflight.estimated_cost_usd:.4f} USD "
            f"(snapshot: {preflight.pricing_snapshot or 'n/a'}, "
            f"incl. {allowance_min:.1f} min boot/build allowance)"
        )
    else:
        cost_str = (
            f"unavailable (snapshot: {preflight.pricing_snapshot or 'none'}, "
            f"est. +{allowance_min:.1f} min boot/build allowance)"
        )
    return "\n".join(
        [
            "=== GCP Benchmark Run Plan ===",
            f"  Run ID:       {job['run_id']}",
            f"  Benchmark:    {job['benchmark']['slug']} ({job['profile']}, {job['trials']} trial(s))",
            f"  Project:      {preflight.project or settings.project}",
            f"  Region:       {preflight.region or settings.region}",
            f"  Zones:        {zones_str}",
            f"  Machines:     {machines}",
            f"  Provisioning: {preflight.provisioning}",
            f"  Time limit:   {job['limits']['run_timeout_s']}s",
            f"  Budget cap:   ${settings.budget_usd:.2f} USD",
            f"  Est. cost:    {cost_str}",
        ]
    )


def confirm_gcp_creation(
    job: dict[str, Any],
    preflight: PreflightResult,
    settings: RunSettings,
    *,
    yes: bool,
    stdin: TextIO | None = None,
    stderr: TextIO | None = None,
) -> None:
    """Print run details and wait for 'yes' unless --yes is set."""
    out = sys.stderr if stderr is None else stderr
    out.write(format_gcp_confirmation(job, preflight, settings) + "\n")
    out.flush()
    if yes:
        return
    inp = sys.stdin if stdin is None else stdin
    out.write("Type 'yes' to create cloud resources and start the run: ")
    out.flush()
    reply = inp.readline().strip().lower()
    if reply != "yes":
        raise BenchError("Run cancelled before creating cloud resources.")


def _state_path(work_dir: Path) -> Path:
    return work_dir / "run_state.json"


def _latest_pointer(repo_root: Path, slug: str) -> Path:
    return repo_root / ".bench_work" / f"latest-{slug}.json"


def _save_run_state(
    repo_root: Path,
    slug: str,
    work_dir: Path,
    *,
    run_id: str,
    provider: str,
    project: str | None,
    region: str | None,
    zone: str | None = None,
    bus_url: str | None = None,
    tf_dir: Path | None = None,
    provisioning: str = "spot",
) -> None:
    payload = {
        "run_id": run_id,
        "slug": slug,
        "provider": provider,
        "project": project,
        "region": region,
        "zone": zone,
        "bus_url": bus_url,
        "tf_dir": str(tf_dir) if tf_dir is not None else None,
        "provisioning": provisioning,
        "work_dir": str(work_dir),
    }
    write_json(_state_path(work_dir), payload, indent=2)
    write_json(_latest_pointer(repo_root, slug), {"run_id": run_id, "work_dir": str(work_dir)}, indent=2)


def _load_latest_state(repo_root: Path, slug: str) -> dict[str, Any]:
    ptr = _latest_pointer(repo_root, slug)
    if not ptr.is_file():
        raise BenchError(
            f"No existing run state found for {slug!r}.",
            hint="Run with --infra or without phase flags first.",
        )
    data = read_json(ptr)
    wdir = Path(str(data["work_dir"]))
    sp = _state_path(wdir)
    if not sp.is_file():
        raise BenchError(f"Missing run_state.json in {wdir}")
    state = read_json(sp)
    if not isinstance(state, dict):
        raise BenchError(f"Corrupt run_state.json in {wdir}")
    return state


def _report_destroy_failure(
    destroy_res: DestroyResult | None,
    destroy_exc: BaseException | None,
    log: logging.Logger,
    stderr: TextIO,
) -> int:
    if destroy_exc is not None:
        msg = f"CRITICAL: DESTROY FAILED: {destroy_exc}"
        log.error(msg)
        stderr.write(f"\n!!! {msg} !!!\n")
        stderr.write("hint: Inspect leftovers with `./bench destroy` or `./bench sweep`.\n")
        stderr.flush()
        return 1
    if destroy_res is not None and not destroy_res.ok:
        if destroy_res.leftovers:
            names = ", ".join(f"{r.kind}:{r.name}" for r in destroy_res.leftovers)
            stderr.write(f"\n!!! CLEANUP AUDIT FOUND LEFTOVERS: {names} !!!\n")
            if destroy_res.error:
                stderr.write(f"error: {destroy_res.error}\n")
            stderr.flush()
            return 3
        err_msg = destroy_res.error or "destroy returned ok=False"
        stderr.write(f"\n!!! DESTROY FAILED: {err_msg} !!!\n")
        if destroy_res.hint:
            stderr.write(f"hint: {destroy_res.hint}\n")
        stderr.flush()
        return 1
    return 0


def _handled_signals() -> tuple[int, ...]:
    sigs = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        sigs.append(signal.SIGHUP)
    return tuple(sigs)


def _install_signal_handlers() -> dict[int, Any] | None:
    if threading.current_thread() is not threading.main_thread():
        return None
    prev = {sig: signal.getsignal(sig) for sig in _handled_signals()}

    def _handler(signum: int, _frame: object) -> None:
        raise _InterruptedBySignal(signum)

    for sig in prev:
        signal.signal(sig, _handler)
    return prev


def _ignore_signals_during_destroy(err: TextIO) -> None:
    if threading.current_thread() is not threading.main_thread():
        return
    notified = False

    def _ignore(signum: int, _frame: object) -> None:
        nonlocal notified
        if not notified:
            notified = True
            try:
                sig_name = signal.Signals(signum).name
            except ValueError:
                sig_name = str(signum)
            try:
                err.write(f"\nIgnoring {sig_name} during cleanup so destroy completes.\n")
                err.flush()
            except Exception:
                pass

    for sig in _handled_signals():
        signal.signal(sig, _ignore)


def _restore_signal_handlers(prev: dict[int, Any] | None) -> None:
    if prev is None or threading.current_thread() is not threading.main_thread():
        return
    for sig, handler in prev.items():
        signal.signal(sig, handler)


def _collect_pre_destroy_diagnostics(
    *,
    provider: Provider,
    repo_root: Path,
    run_id: str,
    work_dir: Path,
    bus: Bus | None,
    project: str | None,
    region: str | None,
    zone: str | None,
    provision: ProvisionResult | None,
    hosts: dict[str, HostInstance],
    log: logging.Logger,
) -> None:
    """Download bus diagnostic prefixes into work_dir/bus/ and call provider.collect_diagnostics."""
    diag_bus = bus
    if diag_bus is None and provision is not None and provision.bus_url:
        try:
            diag_bus = open_runner_bus(provision.bus_url, token_provider=provision.token_provider)
        except Exception as exc:
            log.warning("Pre-destroy bus open failed: %s", exc)
    if diag_bus is not None:
        download_bus_diagnostics(diag_bus, work_dir, log=log)

    collect_fn = getattr(provider, "collect_diagnostics", None)
    if not callable(collect_fn):
        return
    try:
        params = list(inspect.signature(collect_fn).parameters.values())
        if params and params[0].name == "work_dir":
            collect_fn(work_dir, diag_bus, project=project, provision=provision, hosts=hosts)
        else:
            collect_fn(
                DiagnosticsRequest(
                    repo_root=repo_root,
                    run_id=run_id,
                    work_dir=work_dir,
                    bus=diag_bus,
                    project=project,
                    region=region,
                    zone=zone,
                    provision=provision,
                    hosts=hosts,
                    log=log,
                )
            )
    except Exception as exc:
        log.warning("Pre-destroy diagnostics collection failed: %s", exc)


def execute_run(
    repo_root: Path,
    opts: RunOptions,
    *,
    provider_override: Provider | None = None,
    stdin: TextIO | None = None,
    stderr: TextIO | None = None,
    build_unit_fn: Callable[..., dict[str, Any]] | None = None,
) -> int:
    """Execute the configured benchmark run lifecycle and return CLI exit code."""
    err_stream = sys.stderr if stderr is None else stderr
    all_phases = not (opts.phase_infra or opts.phase_run or opts.phase_destroy or opts.phase_report)
    do_infra = all_phases or opts.phase_infra
    do_run = all_phases or opts.phase_run
    do_destroy = (all_phases or opts.phase_destroy) and not opts.keep_infra
    do_report = all_phases or opts.phase_report

    if opts.keep_infra and (do_infra or do_run):
        err_stream.write(
            "WARNING: --keep-infra is set; infrastructure will NOT be destroyed automatically!\n"
        )
        err_stream.flush()

    val_results, val_ok = run_validate(repo_root, slug=opts.slug, no_terraform=opts.local)
    if not val_ok:
        for res in val_results:
            if res.status == "FAIL":
                err_stream.write(f"FAIL  {res.check_id}  {res.file}: {res.message}\n")
        raise ValidationError(
            f"Validation failed for {opts.slug!r}.",
            hint=f"Run `./bench validate {opts.slug}` for details.",
        )

    provider_name = "local" if opts.local else "gcp"
    profile = opts.profile or ("smoke" if opts.local else "full")
    settings = resolve_run_settings(
        repo_root,
        project_flag=opts.project,
        region_flag=opts.region,
        zones_flag=opts.zones,
        budget_flag=opts.budget_usd,
        spot_flag=opts.spot,
        on_demand_flag=opts.on_demand,
    )
    git_info = get_git_info(repo_root)

    if provider_name == "gcp" and (do_infra or do_run):
        verify_smoke_record(repo_root, opts.slug)
        if git_info.dirty and not opts.allow_dirty:
            raise BenchError(
                "Refusing GCP run with uncommitted changes in git working tree.",
                hint="Commit or stash changes, or pass --allow-dirty (run will not be registered).",
            )

    provider: Provider
    if provider_override is not None:
        provider = provider_override
    elif provider_name == "local":
        provider = LocalProvider()
    else:
        provider = load_gcp_provider()

    if do_infra:
        rid = make_run_id(git_info.commit)
        work_dir = repo_root / ".bench_work" / "runs" / rid
        work_dir.mkdir(parents=True, exist_ok=True)
        bench_dir = repo_root / "benchmarks" / opts.slug
        bm = load_benchmark_manifest(bench_dir / "benchmark.yaml")
        sm = load_scenarios_manifest(bench_dir / "workload" / "scenarios.yaml", benchmark_dir=bench_dir)
        job = resolve_job(
            bm,
            sm,
            run_id=rid,
            provider=provider_name,
            profile=profile,
            trials=opts.trials,
            git_commit=git_info.commit,
            git_dirty=git_info.dirty,
            scenario_filter=opts.scenarios or None,
            candidate_filter=opts.candidates or None,
            repo_root=repo_root,
            allow_missing_images=provider_override is not None,
        )
        project = require_project(settings, stdin=stdin, stderr=err_stream) if provider_name == "gcp" else None
    else:
        state = _load_latest_state(repo_root, opts.slug)
        rid = str(state["run_id"])
        work_dir = Path(str(state["work_dir"]))
        job_file = work_dir / "job.json"
        job = read_json(job_file) if job_file.is_file() else {}
        project = state.get("project")

    log = setup_logging(verbose=opts.verbose, log_file=work_dir / "logs" / "runner.log")
    preflight: PreflightResult | None = None
    prov_res: ProvisionResult | None = None
    sup_res: SuperviseResult | None = None
    collected = None
    bus: Bus | None = None
    provision_started = False
    interrupted_sig: int | None = None
    main_exc: BaseException | None = None
    destroy_res: DestroyResult | None = None
    destroy_exc: BaseException | None = None

    prev_signals = _install_signal_handlers() if (do_destroy and (do_infra or do_run)) else None
    try:
        if do_infra:
            preflight = provider.preflight(
                PreflightRequest(
                    repo_root=repo_root,
                    run_id=rid,
                    job=job,
                    work_dir=work_dir,
                    project=project,
                    region=settings.region,
                    zones=settings.zones,
                    provisioning=settings.provisioning,
                    budget_usd=settings.budget_usd,
                    verbose=opts.verbose,
                    yes=opts.yes,
                    log=log,
                )
            )
            if provider_name == "gcp":
                confirm_gcp_creation(
                    job, preflight, settings, yes=opts.yes, stdin=stdin, stderr=err_stream
                )
            write_json(work_dir / "job.json", job, indent=2)
            _save_run_state(
                repo_root,
                opts.slug,
                work_dir,
                run_id=rid,
                provider=provider_name,
                project=project,
                region=preflight.region or settings.region,
                provisioning=preflight.provisioning,
            )
            provision_started = True
            prov_res = provider.provision(
                ProvisionRequest(
                    repo_root=repo_root,
                    run_id=rid,
                    job=job,
                    preflight=preflight,
                    work_dir=work_dir,
                    verbose=opts.verbose,
                    log=log,
                )
            )
            if prov_res.network_override is not None:
                job["network"] = prov_res.network_override
            write_json(work_dir / "job.json", job, indent=2)
            _save_run_state(
                repo_root,
                opts.slug,
                work_dir,
                run_id=rid,
                provider=provider_name,
                project=project,
                region=prov_res.region or settings.region,
                zone=prov_res.zone,
                bus_url=prov_res.bus_url,
                tf_dir=prov_res.tf_dir,
                provisioning=prov_res.provisioning,
            )

            bus = open_runner_bus(prov_res.bus_url, token_provider=prov_res.token_provider)
            bundle_path, _ = build_bundle(repo_root, opts.slug, work_dir / "bundle.tar.gz")
            bus.put_json("job.json", job)
            bus.put_file("bundle.tar.gz", bundle_path)
            bus.put_json(
                "control/epoch.json",
                {"epoch": prov_res.epoch, "reason": "initial", "at": _utc_now()},
            )
        else:
            state = _load_latest_state(repo_root, opts.slug)
            bus_url = state.get("bus_url")
            prov_res = ProvisionResult(
                run_id=rid,
                provider=str(state.get("provider") or provider_name),
                bus_url=str(bus_url or ""),
                zone=state.get("zone"),
                region=state.get("region"),
                provisioning=str(state.get("provisioning") or settings.provisioning),
                tf_dir=Path(state["tf_dir"]) if state.get("tf_dir") else None,
            )
            preflight = PreflightResult(
                ok=True,
                provider=provider_name,
                project=project,
                region=prov_res.region,
                provisioning=prov_res.provisioning,
            )
            bus = open_runner_bus(prov_res.bus_url) if prov_res.bus_url else None

        if do_run:
            assert prov_res is not None and preflight is not None and bus is not None
            sup_res = provider.supervise(
                SuperviseRequest(
                    repo_root=repo_root,
                    run_id=rid,
                    job=job,
                    bus=bus,
                    preflight=preflight,
                    provision=prov_res,
                    work_dir=work_dir,
                    budget_usd=settings.budget_usd,
                    run_timeout_s=float(job["limits"]["run_timeout_s"]),
                    verbose=opts.verbose,
                    log=log,
                )
            )
            if not sup_res.ok:
                raise BenchError(
                    sup_res.error or f"Run failed with status {sup_res.status!r}",
                    hint=sup_res.hint,
                )
            collected = collect_from_bus(bus, job, work_dir, build_unit_fn=build_unit_fn)
    except _InterruptedBySignal as exc:
        interrupted_sig = exc.signum
        main_exc = exc
        err_stream.write(f"\nInterrupted by signal {exc.signum}; running destroy before exit...\n")
        err_stream.flush()
    except KeyboardInterrupt as exc:
        interrupted_sig = signal.SIGINT
        main_exc = exc
        err_stream.write("\nInterrupted (Ctrl-C); running destroy before exit...\n")
        err_stream.flush()
    except BaseException as exc:
        main_exc = exc
    finally:
        if do_destroy and (provision_started or (not do_infra and opts.phase_destroy)):
            _ignore_signals_during_destroy(err_stream)
            _collect_pre_destroy_diagnostics(
                provider=provider,
                repo_root=repo_root,
                run_id=rid,
                work_dir=work_dir,
                bus=bus,
                project=project,
                region=prov_res.region if prov_res else settings.region,
                zone=(sup_res.zone if sup_res else None) or (prov_res.zone if prov_res else None),
                provision=prov_res,
                hosts=dict(sup_res.hosts) if (sup_res and sup_res.hosts) else {},
                log=log,
            )
            try:
                destroy_res = provider.destroy(
                    DestroyRequest(
                        repo_root=repo_root,
                        run_id=rid,
                        work_dir=work_dir,
                        project=project,
                        region=prov_res.region if prov_res else settings.region,
                        zone=prov_res.zone if prov_res else None,
                        provision=prov_res,
                        assume_yes=True,
                        verbose=opts.verbose,
                        log=log,
                    )
                )
            except BaseException as exc:
                destroy_exc = exc
        _restore_signal_handlers(prev_signals)

    destroy_rc = _report_destroy_failure(destroy_res, destroy_exc, log, err_stream)

    if main_exc is not None:
        if interrupted_sig is not None:
            return destroy_rc if destroy_rc != 0 else (128 + interrupted_sig)
        if destroy_rc != 0:
            if isinstance(main_exc, BenchError):
                for line in main_exc.format_lines():
                    err_stream.write(line + "\n")
            else:
                err_stream.write(f"error: {main_exc}\n")
            err_stream.flush()
            return destroy_rc
        raise main_exc

    if destroy_rc != 0:
        return destroy_rc

    if do_report and not do_run and not do_infra:
        derive_mod = import_feature_module("helpers.reporting.derive", "report")
        derive_mod.refresh(repo_root, check=False, slug=opts.slug)
        return 0

    if do_run and collected is not None and sup_res is not None:
        env_meta = {
            "provider": provider_name,
            "region": sup_res.zone.rsplit("-", 1)[0]
            if (provider_name == "gcp" and sup_res.zone and "-" in sup_res.zone)
            else (prov_res.region if prov_res else settings.region),
            "zone": sup_res.zone or (prov_res.zone if prov_res else "local"),
            "provisioning": prov_res.provisioning if prov_res else settings.provisioning,
            "preemptions": sup_res.preemptions,
            "epochs": max(sup_res.epochs, collected.epochs),
        }
        summary, timeseries, out_dir = finalize_run_outputs(
            repo_root,
            job,
            collected,
            work_dir,
            environment=env_meta,
            estimated_cost_usd=sup_res.estimated_cost_usd,
            started_at=sup_res.started_at or (prov_res.started_at if prov_res else _utc_now()),
            finished_at=sup_res.finished_at or _utc_now(),
            render_reports=(provider_name == "local" and do_report),
        )

        if provider_name == "local":
            if not opts.scenarios and not opts.candidates:
                write_smoke_record(repo_root, opts.slug, rid)
            log.info("Local run outputs saved to %s (not registered)", out_dir)
        elif do_report and job["profile"] == "full" and not job["git"]["dirty"]:
            reg_dir = register(repo_root, job, summary, timeseries, refresh_reports=True)
            log.info("Registered run results at %s", reg_dir)
            if not opts.no_commit:
                sha = commit_registered_run(repo_root, opts.slug, rid, push=opts.push)
                log.info("Committed registered run at %s", sha[:8])

    return 0
