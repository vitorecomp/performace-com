"""GcpProvider implementing helpers.runner.provider.Provider for Google Cloud."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from helpers.common.errors import BenchError
from helpers.runner.gcp.cleanup import SweepResult, audit_leftovers, sweep
from helpers.runner.gcp.client import CloudClient, GcloudClient
from helpers.runner.gcp.placement import (
    DEFAULT_TRANSIENT_BACKOFF_S,
    DEFAULT_TRANSIENT_RETRIES,
    provision_with_failover,
)
from helpers.runner.gcp.preflight import run_preflight
from helpers.runner.gcp.pricing import (
    PRICING_BASIS,
    PricingSnapshot,
    estimate_run_cost,
    load_pricing_snapshot,
)
from helpers.runner.gcp.supervise import (
    DEFAULT_HEARTBEAT_TIMEOUT_S,
    DEFAULT_POLL_S,
    BudgetExceededError,
    EpochInfo,
    RunTimeoutError,
    supervise_run,
)
from helpers.runner.gcp.terraform import StagedTerraform, TerraformError, TerraformRunner
from helpers.runner.provider import (
    DestroyRequest,
    DestroyResult,
    HostInstance,
    LeftoverResource,
    PreflightRequest,
    PreflightResult,
    ProvisionRequest,
    ProvisionResult,
    SuperviseRequest,
    SuperviseResult,
)


BOOT_AND_BUILD_ALLOWANCE_S = 300.0
_BUS_TOKEN_CACHE_TTL_S = 300.0


class _CachingAdcTokenProvider:
    """Thread-safe caching wrapper with 401 invalidation for GcsBus ADC tokens."""

    def __init__(
        self,
        fetch_token: Callable[[], str],
        *,
        ttl_s: float = _BUS_TOKEN_CACHE_TTL_S,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch_token = fetch_token
        self._ttl_s = ttl_s
        self._clock_fn = clock_fn
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at: float = 0.0

    def __call__(self) -> str:
        with self._lock:
            now = self._clock_fn()
            if self._token is not None and now < self._expires_at:
                return self._token
            token = self._fetch_token()
            self._token = token
            self._expires_at = now + max(0.0, self._ttl_s)
            return token

    def invalidate(self) -> None:
        with self._lock:
            self._token = None
            self._expires_at = 0.0


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_bucket_name(project_id: str, run_id: str) -> str:
    """Build a globally unique GCS bucket name starting with perfbench-<run_id>-."""
    digest = hashlib.sha256(f"{project_id}:{run_id}".encode("utf-8")).hexdigest()[:8]
    return f"perfbench-{run_id}-{digest}"


def _host_machine_types(job: Mapping[str, Any]) -> dict[str, str]:
    hosts = (job.get("topology") or {}).get("hosts") or {}
    return {
        str(role): str(cfg["machine_type"])
        for role, cfg in hosts.items()
        if isinstance(cfg, Mapping) and cfg.get("machine_type")
    }


def _estimate_job_duration_s(job: Mapping[str, Any]) -> float:
    scen_map = {
        str(s["name"]): s
        for s in (job.get("scenarios") or [])
        if isinstance(s, Mapping) and s.get("name")
    }
    total = 0.0
    for unit in job.get("units") or []:
        if not isinstance(unit, Mapping):
            continue
        scen = scen_map.get(str(unit.get("scenario") or ""))
        if scen is None:
            continue
        warmup = scen.get("warmup") or {}
        stages = scen.get("stages") or []
        total += float(scen.get("idle_sample_s") or 0)
        total += float(warmup.get("duration_s") or 0)
        total += sum(float(st.get("duration_s") or 0) for st in stages if isinstance(st, Mapping))
        total += float(scen.get("cooldown_s") or 0)
    # Include a stated allowance for VM boot, container runtime setup, and builds.
    return total + BOOT_AND_BUILD_ALLOWANCE_S


def _instances_from_tf_outputs(
    outputs: Mapping[str, Any],
    *,
    default_zone: str,
    default_provisioning: str,
) -> dict[str, HostInstance]:
    raw_insts = outputs.get("instances")
    if not isinstance(raw_insts, Mapping):
        return {}
    hosts: dict[str, HostInstance] = {}
    for role, item in raw_insts.items():
        if not isinstance(item, Mapping):
            continue
        hosts[str(role)] = HostInstance(
            role=str(role),
            name=str(item.get("name") or ""),
            instance_id=str(item.get("instance_id") or ""),
            zone=str(item.get("zone") or default_zone),
            machine_type=str(item.get("machine_type") or ""),
            provisioning=str(item.get("provisioning") or default_provisioning),
            internal_ip=str(item.get("internal_ip") or ""),
        )
    return hosts


def _normalize_provisioning(raw: str) -> str:
    cleaned = raw.strip().lower().replace("-", "_")
    if cleaned in ("standard", "on_demand", "ondemand"):
        return "standard"
    return "spot"


def _build_tf_base_vars(
    *,
    job: Mapping[str, Any],
    project_id: str,
    region: str,
    bucket_name: str,
    run_id: str,
    provisioning: str,
) -> dict[str, Any]:
    topology = job.get("topology") or {}
    hosts = topology.get("hosts") or {}
    ports = (job.get("network") or {}).get("ports") or {}
    sut_cfg = job.get("sut") or {}
    limits = job.get("limits") or {}

    max_dur = int(limits.get("run_timeout_s") or 5400)
    max_dur = max(120, min(5400, max_dur))

    tf_vars: dict[str, Any] = {
        "project_id": project_id,
        "region": region,
        "bucket_name": bucket_name,
        "run_id": run_id,
        "benchmark_slug": str((job.get("benchmark") or {}).get("slug") or "benchmark"),
        "arch": str(topology.get("arch") or "amd64"),
        "provisioning": _normalize_provisioning(provisioning),
        "sut_machine_type": str((hosts.get("sut") or {}).get("machine_type") or ""),
        "loadgen_machine_type": str((hosts.get("loadgen") or {}).get("machine_type") or ""),
        "sut_port": int(ports.get("sut") or sut_cfg.get("port") or 8080),
        "node_exporter_port": int(ports.get("node_exporter") or 9100),
        "cgroup_exporter_port": int(ports.get("cgroup_exporter") or 9101),
        "max_run_duration_s": max_dur,
    }
    if str(topology.get("kind") or "vm-pair") == "vm-tier":
        dep_host = hosts.get("dependency") or {}
        tf_vars["dependency_machine_type"] = str(dep_host.get("machine_type") or "")
        dep_ports = sorted(
            {
                int(dep["port"])
                for dep in (job.get("dependencies") or [])
                if isinstance(dep, Mapping) and dep.get("port") is not None
            }
        )
        tf_vars["dependency_ports"] = dep_ports
    return tf_vars


def _emit_fn(log: Any) -> Callable[[str], None]:
    def _emit(msg: str) -> None:
        if log is not None and hasattr(log, "info"):
            log.info("%s", msg)

    return _emit


class GcpProvider:
    """Google Cloud Provider implementing helpers.runner.provider.Provider."""

    name: str = "gcp"

    def __init__(
        self,
        *,
        client: CloudClient | None = None,
        tf_runner: TerraformRunner | None = None,
        poll_s: float = DEFAULT_POLL_S,
        heartbeat_timeout_s: float = DEFAULT_HEARTBEAT_TIMEOUT_S,
        backoff_s: float = 15.0,
        transient_retries: int = DEFAULT_TRANSIENT_RETRIES,
        transient_backoff_s: float = DEFAULT_TRANSIENT_BACKOFF_S,
        max_placement_rounds: int = 0,
        max_preemptions: int = 10,
        clock_fn: Callable[[], float] = time.monotonic,
        wall_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client: CloudClient = client or GcloudClient()
        self._tf_runner = tf_runner
        self._poll_s = poll_s
        self._heartbeat_timeout_s = heartbeat_timeout_s
        self._backoff_s = backoff_s
        self._transient_retries = transient_retries
        self._transient_backoff_s = transient_backoff_s
        self._max_placement_rounds = max_placement_rounds
        self._max_preemptions = max_preemptions
        self._clock_fn = clock_fn
        self._wall_fn = wall_fn
        self._sleep_fn = sleep_fn
        self._last_hosts: dict[str, HostInstance] = {}
        self._last_epoch: int = 1
        self._last_project: str | None = None

    def _get_tf(self, log: Any = None) -> TerraformRunner:
        if self._tf_runner is not None:
            return self._tf_runner
        return TerraformRunner(emit=_emit_fn(log))

    def preflight(self, req: PreflightRequest) -> PreflightResult:
        """Validate auth, project, APIs, quotas, zones, and pricing without creating anything."""
        machine_types = _host_machine_types(req.job)
        prov = _normalize_provisioning(req.provisioning)
        report = run_preflight(
            self._client,
            project_id=req.project or "",
            region=req.region,
            host_machine_types=machine_types,
            requested_zones=req.zones,
            provisioning=prov,
        )

        snapshot: PricingSnapshot | None = load_pricing_snapshot(repo_root=req.repo_root)
        warnings = list(report.warnings)

        sut_mt = machine_types.get("sut", "")
        sut_rates = (
            snapshot.machine_rates(report.region, sut_mt)
            if (snapshot is not None and sut_mt)
            else None
        ) or {"on_demand": None, "spot": None}

        est_dur_s = _estimate_job_duration_s(req.job)
        est_cost, price_warnings = estimate_run_cost(
            snapshot,
            region=report.region,
            machine_types=machine_types,
            duration_s=est_dur_s,
            provisioning=prov,
        )
        warnings.extend(price_warnings)

        total_hr: float | None = None
        if snapshot is not None and machine_types:
            rates = [snapshot.hourly_rate(report.region, mt, prov) for mt in machine_types.values()]
            if all(r is not None for r in rates):
                total_hr = round(sum(float(r) for r in rates if r is not None), 6)

        snap_rel: str | None = None
        if snapshot is not None:
            try:
                snap_rel = snapshot.path.resolve().relative_to(req.repo_root.resolve()).as_posix()
            except ValueError:
                snap_rel = str(snapshot.path)

        return PreflightResult(
            ok=True,
            provider=self.name,
            project=report.project_id,
            region=report.region,
            zones=report.zones,
            provisioning=prov,
            machine_types=machine_types,
            sut_usd_per_hour=sut_rates,
            total_usd_per_hour=total_hr,
            estimated_cost_usd=est_cost,
            pricing_snapshot=snap_rel,
            warnings=tuple(warnings),
            notes={
                "account": report.account,
                "required_vcpus": report.required_vcpus,
                "pricing_basis": snapshot.basis if snapshot is not None else PRICING_BASIS,
                "pricing_date": snapshot.effective_date if snapshot is not None else None,
                "boot_and_build_allowance_s": BOOT_AND_BUILD_ALLOWANCE_S,
            },
        )

    def provision(self, req: ProvisionRequest) -> ProvisionResult:
        """Stage per-run Terraform files and provision infrastructure with zone failover."""
        project_id = req.preflight.project
        region = req.preflight.region
        if not project_id or not region:
            raise BenchError(
                "Preflight result is missing project or region.",
                hint="Run preflight before provision.",
            )

        topology = str((req.job.get("topology") or {}).get("kind") or "vm-pair")
        tf = self._get_tf(req.log)
        tf_dir = req.work_dir / "tf"
        log_dir = req.work_dir / "logs"
        staged = tf.stage_workspace(req.repo_root, topology, tf_dir)

        bucket_name = make_bucket_name(project_id, req.run_id)
        base_vars = _build_tf_base_vars(
            job=req.job,
            project_id=project_id,
            region=region,
            bucket_name=bucket_name,
            run_id=req.run_id,
            provisioning=req.preflight.provisioning,
        )
        tf.write_meta(
            staged,
            {
                "project_id": project_id,
                "region": region,
                "topology": topology,
                "bucket_name": bucket_name,
                "run_id": req.run_id,
                "benchmark_slug": base_vars["benchmark_slug"],
            },
        )

        run_timeout_s = float((req.job.get("limits") or {}).get("run_timeout_s") or 5400.0)
        deadline = self._clock_fn() + run_timeout_s
        placement = provision_with_failover(
            tf,
            staged,
            base_vars=base_vars,
            zones=req.preflight.zones,
            epoch=1,
            log_dir=log_dir,
            verbose=req.verbose,
            max_rounds=self._max_placement_rounds,
            backoff_s=self._backoff_s,
            transient_retries=self._transient_retries,
            transient_backoff_s=self._transient_backoff_s,
            deadline_monotonic=deadline,
            sleep_fn=self._sleep_fn,
            clock_fn=self._clock_fn,
            emit=_emit_fn(req.log),
        )

        outputs = placement.outputs
        bus_url = str(outputs.get("bus_url") or f"gs://{bucket_name}/runs/{req.run_id}")
        hosts = _instances_from_tf_outputs(
            outputs,
            default_zone=placement.zone,
            default_provisioning=req.preflight.provisioning,
        )
        self._last_hosts = dict(hosts)
        self._last_epoch = 1
        self._last_project = project_id

        return ProvisionResult(
            run_id=req.run_id,
            provider=self.name,
            bus_url=bus_url,
            token_provider=_CachingAdcTokenProvider(
                self._client.print_access_token,
                clock_fn=self._clock_fn,
            ),
            zone=placement.zone,
            region=region,
            provisioning=req.preflight.provisioning,
            epoch=1,
            hosts=hosts,
            tf_dir=staged.tf_dir,
            bucket=bucket_name,
            started_at=_utc_now(),
            metadata={
                "topology": topology,
                "base_vars": base_vars,
                "zones": list(req.preflight.zones),
                "placement_attempts": placement.attempts,
            },
        )

    def supervise(self, req: SuperviseRequest) -> SuperviseResult:
        """Monitor the cloud run for completion, failures, preemptions, budget, and timeout."""
        started_at = req.provision.started_at or _utc_now()
        project_id = req.preflight.project or ""
        region = req.provision.region or req.preflight.region or "us-central1"
        provisioning = req.provision.provisioning
        tf = self._get_tf(req.log)
        tf_dir = req.provision.tf_dir or (req.work_dir / "tf")
        log_dir = req.work_dir / "logs"
        topology = str(
            req.provision.metadata.get("topology")
            or (req.job.get("topology") or {}).get("kind")
            or "vm-pair"
        )
        root_dir = tf_dir / topology
        staged = StagedTerraform(
            tf_dir=tf_dir,
            root_dir=root_dir,
            topology=topology,
            tfvars_path=root_dir / "terraform.tfvars.json",
            meta_path=tf_dir / "run_meta.json",
        )

        base_vars: dict[str, Any] = dict(req.provision.metadata.get("base_vars") or {})
        if not base_vars:
            base_vars = _build_tf_base_vars(
                job=req.job,
                project_id=project_id,
                region=region,
                bucket_name=req.provision.bucket or make_bucket_name(project_id, req.run_id),
                run_id=req.run_id,
                provisioning=provisioning,
            )

        zones = tuple(req.provision.metadata.get("zones") or req.preflight.zones)
        if not zones and req.provision.zone:
            zones = (req.provision.zone,)

        current_hosts: dict[str, HostInstance] = dict(req.provision.hosts)
        machine_types = {
            role: (h.machine_type or req.preflight.machine_types.get(role, ""))
            for role, h in current_hosts.items()
        } or dict(req.preflight.machine_types)
        initial_epoch = EpochInfo(
            epoch=req.provision.epoch,
            zone=req.provision.zone or (zones[0] if zones else ""),
            instance_names={role: h.name for role, h in current_hosts.items()},
            machine_types=machine_types,
            provisioning=provisioning,
            started_monotonic=self._clock_fn(),
        )

        deadline = self._clock_fn() + req.run_timeout_s
        pricing = load_pricing_snapshot(repo_root=req.repo_root)
        state = {
            "epoch": initial_epoch.epoch,
            "preemptions": 0,
            "zone": initial_epoch.zone,
        }

        def _replace_hosts(next_epoch: int, prev_zone: str) -> EpochInfo:
            nonlocal current_hosts
            placement = provision_with_failover(
                tf,
                staged,
                base_vars=base_vars,
                zones=zones,
                epoch=next_epoch,
                log_dir=log_dir,
                verbose=req.verbose,
                avoid_zone=prev_zone,
                max_rounds=self._max_placement_rounds,
                backoff_s=self._backoff_s,
                transient_retries=self._transient_retries,
                transient_backoff_s=self._transient_backoff_s,
                deadline_monotonic=deadline,
                sleep_fn=self._sleep_fn,
                clock_fn=self._clock_fn,
                emit=_emit_fn(req.log),
            )
            current_hosts = _instances_from_tf_outputs(
                placement.outputs,
                default_zone=placement.zone,
                default_provisioning=provisioning,
            )
            self._last_hosts = dict(current_hosts)
            self._last_epoch = next_epoch
            state["epoch"] = next_epoch
            state["preemptions"] = int(state["preemptions"]) + 1
            state["zone"] = placement.zone
            return EpochInfo(
                epoch=next_epoch,
                zone=placement.zone,
                instance_names={role: h.name for role, h in current_hosts.items()},
                machine_types=machine_types,
                provisioning=provisioning,
                started_monotonic=self._clock_fn(),
            )

        try:
            res = supervise_run(
                client=self._client,
                bus=req.bus,
                project_id=project_id,
                region=region,
                initial_epoch=initial_epoch,
                replace_hosts=_replace_hosts,
                pricing=pricing,
                run_id=req.run_id,
                budget_usd=req.budget_usd,
                run_timeout_s=req.run_timeout_s,
                poll_s=self._poll_s,
                heartbeat_timeout_s=self._heartbeat_timeout_s,
                max_preemptions=self._max_preemptions,
                clock_fn=self._clock_fn,
                wall_fn=self._wall_fn,
                sleep_fn=self._sleep_fn,
                emit=_emit_fn(req.log),
            )
            return SuperviseResult(
                ok=True,
                status="complete",
                epochs=res.epochs,
                preemptions=res.preemptions,
                zone=res.final_zone,
                hosts=dict(current_hosts),
                started_at=started_at,
                finished_at=_utc_now(),
                estimated_cost_usd=res.estimated_spend_usd,
            )
        except BudgetExceededError as exc:
            return SuperviseResult(
                ok=False,
                status="budget_exceeded",
                epochs=int(state["epoch"]),
                preemptions=int(state["preemptions"]),
                zone=str(state["zone"]) or None,
                hosts=dict(current_hosts),
                started_at=started_at,
                finished_at=_utc_now(),
                estimated_cost_usd=exc.estimated_spend_usd,
                error=exc.message,
                hint=exc.hint,
            )
        except RunTimeoutError as exc:
            return SuperviseResult(
                ok=False,
                status="timeout",
                epochs=int(state["epoch"]),
                preemptions=int(state["preemptions"]),
                zone=str(state["zone"]) or None,
                hosts=dict(current_hosts),
                started_at=started_at,
                finished_at=_utc_now(),
                error=exc.message,
                hint=exc.hint,
            )
        except BenchError as exc:
            failed_raw = req.bus.get_json("status/failed.json")
            failed_payload = dict(failed_raw) if isinstance(failed_raw, Mapping) else None
            return SuperviseResult(
                ok=False,
                status="failed",
                epochs=int(state["epoch"]),
                preemptions=int(state["preemptions"]),
                zone=str(state["zone"]) or None,
                hosts=dict(current_hosts),
                started_at=started_at,
                finished_at=_utc_now(),
                error=exc.message,
                hint=exc.hint,
                failed_payload=failed_payload,
            )

    def collect_diagnostics(
        self,
        req_or_work_dir: Any,
        bus: Any = None,
        *,
        project: str | None = None,
        provision: ProvisionResult | None = None,
        hosts: Mapping[str, HostInstance] | None = None,
        log: Any = None,
    ) -> list[Path]:
        """Save GCE serial console output for any host that never wrote a heartbeat.

        Accepts either a ``DiagnosticsRequest`` (from ``lifecycle.py``) or a direct
        ``work_dir: Path``. Never raises so destroy is never blocked.
        """
        if isinstance(req_or_work_dir, Path):
            work_dir = req_or_work_dir
            active_bus = bus
            project_id = project
            prov = provision
            explicit_hosts = hosts
            logger = log
        else:
            work_dir = Path(getattr(req_or_work_dir, "work_dir"))
            active_bus = getattr(req_or_work_dir, "bus", bus)
            project_id = getattr(req_or_work_dir, "project", project)
            prov = getattr(req_or_work_dir, "provision", provision)
            explicit_hosts = getattr(req_or_work_dir, "hosts", hosts)
            logger = getattr(req_or_work_dir, "log", log)

        if not project_id:
            project_id = self._last_project
        if not project_id:
            meta_path = work_dir / "tf" / "run_meta.json"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        project_id = str(meta.get("project_id") or "") or None
                except (OSError, json.JSONDecodeError):
                    pass

        host_map: dict[str, HostInstance] = {}
        if explicit_hosts:
            host_map = dict(explicit_hosts)
        elif self._last_hosts:
            host_map = dict(self._last_hosts)
        elif prov is not None and prov.hosts:
            host_map = dict(prov.hosts)

        if not project_id or not host_map:
            return []

        active_epoch = self._last_epoch if self._last_hosts else (prov.epoch if prov else 1)
        logs_dir = work_dir / "logs"
        saved: list[Path] = []

        for role, host in sorted(host_map.items()):
            if not host.name or not host.zone:
                continue
            hb: Any = None
            if active_bus is not None:
                try:
                    hb = active_bus.get_json(f"heartbeat/{role}.json")
                except Exception:
                    hb = None
            if hb is None:
                disk_hb = work_dir / "bus" / "heartbeat" / f"{role}.json"
                if disk_hb.is_file():
                    try:
                        hb = json.loads(disk_hb.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        hb = None

            # Skip serial console capture if this host already wrote a heartbeat for active_epoch.
            if isinstance(hb, Mapping):
                hb_epoch = hb.get("epoch")
                if hb_epoch is None or int(hb_epoch) >= active_epoch:
                    continue

            try:
                serial_text = self._client.get_serial_port_output(
                    project_id, host.zone, host.name, port=1
                )
                logs_dir.mkdir(parents=True, exist_ok=True)
                out_path = logs_dir / f"serial-{role}.log"
                body = (
                    serial_text
                    if serial_text
                    else f"(no serial port 1 output returned for {host.name} in {host.zone})\n"
                )
                out_path.write_text(body, encoding="utf-8")
                saved.append(out_path)
            except Exception as exc:
                if logger is not None and hasattr(logger, "warning"):
                    logger.warning("Failed to capture serial console for %s: %s", host.name, exc)

        return saved

    def destroy(self, req: DestroyRequest) -> DestroyResult:
        """Idempotently destroy Terraform state for run_id and audit leftovers."""
        tf = self._get_tf(req.log)
        tf_dir = (req.provision.tf_dir if req.provision and req.provision.tf_dir else None) or (
            req.work_dir / "tf"
        )
        log_dir = req.work_dir / "logs"

        meta: dict[str, Any] = {}
        meta_path = tf_dir / "run_meta.json"
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, json.JSONDecodeError):
                meta = {}

        project_id = req.project or str(meta.get("project_id") or "")
        topology = str(
            (req.provision.metadata.get("topology") if req.provision else None)
            or meta.get("topology")
            or ""
        )
        root_dir: Path | None = None
        if topology and (tf_dir / topology).is_dir():
            root_dir = tf_dir / topology
        else:
            for cand in ("vm-pair", "vm-tier"):
                if (tf_dir / cand).is_dir():
                    root_dir = tf_dir / cand
                    break

        destroyed: list[str] = []
        destroy_error: str | None = None
        destroy_hint: str | None = None

        if root_dir is not None:
            try:
                did_destroy = tf.destroy(
                    root_dir,
                    log_dir=log_dir,
                    verbose=req.verbose,
                    project_id=project_id or None,
                )
                if did_destroy:
                    destroyed.append(f"terraform:{root_dir.name}:{req.run_id}")
            except TerraformError as exc:
                destroy_error = exc.message
                destroy_hint = exc.hint

        leftovers: list[LeftoverResource] = []
        audit_error: str | None = None
        sweep_errors: list[str] = []
        if project_id:
            try:
                owned = audit_leftovers(self._client, project_id, run_id=req.run_id)
                if owned and req.assume_yes:
                    sweep_res = sweep(self._client, project_id, run_id=req.run_id, delete=True)
                    for item in sweep_res.deleted:
                        destroyed.append(f"sweep:{item.kind}:{item.name}")
                    sweep_errors.extend(sweep_res.errors)
                    if req.log is not None:
                        names = ", ".join(item.describe() for item in sweep_res.deleted)
                        req.log.warning(
                            "Fallback sweep for run %s deleted %d leftover resource(s)%s%s.",
                            req.run_id,
                            len(sweep_res.deleted),
                            f": {names}" if names else "",
                            f" ({len(sweep_res.errors)} error(s))" if sweep_res.errors else "",
                        )
                    owned = audit_leftovers(self._client, project_id, run_id=req.run_id)
                leftovers = [
                    LeftoverResource(
                        kind=item.kind,
                        name=item.name,
                        location=item.location,
                        detail=item.describe(),
                    )
                    for item in owned
                ]
                if not leftovers and not sweep_errors and req.log is not None:
                    req.log.info("Cleanup audit: 0 leftover resource(s) for run %s.", req.run_id)
            except Exception as exc:
                audit_error = f"Cleanup audit failed for project {project_id}: {exc}"

        errors = [e for e in (destroy_error, *sweep_errors, audit_error) if e]
        if leftovers and not destroy_error:
            errors.append(
                f"Cleanup audit found {len(leftovers)} leftover resource(s) for run {req.run_id}."
            )
            if not destroy_hint:
                destroy_hint = (
                    f"Run `./bench sweep --project {project_id} --yes` to delete leftovers."
                )

        ok = len(errors) == 0 and len(leftovers) == 0
        return DestroyResult(
            ok=ok,
            destroyed=tuple(destroyed),
            leftovers=tuple(leftovers),
            error="\n".join(errors) if errors else None,
            hint=destroy_hint,
        )


def sweep_project(
    project_id: str,
    *,
    delete: bool = False,
    run_id: str | None = None,
    client: CloudClient | None = None,
) -> SweepResult:
    """CLI convenience wrapper for `./bench sweep [--project ID] [--yes]`."""
    if not project_id or not project_id.strip():
        raise BenchError(
            "GCP project ID is required for sweep.",
            hint="Pass --project <id> or set GCP_PROJECT.",
        )
    active_client = client or GcloudClient()
    return sweep(active_client, project_id.strip(), run_id=run_id, delete=delete)
