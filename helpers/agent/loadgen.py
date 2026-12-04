"""Load-generator host agent (`python3 -m helpers.agent loadgen --bus <url>`)."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import time
from typing import Any, Callable

from helpers.agent.common import (
    AgentFatalError,
    AgentLog,
    AgentServices,
    EpochSupersededError,
    HeartbeatWriter,
    check_epoch_and_failure,
    default_services,
    sleep_with_heartbeat,
    utc_now_iso,
    write_failed_status,
)
from helpers.agent.conformance import run_conformance
from helpers.agent.containers import ContainerRuntime
from helpers.common.bus import Bus
from helpers.common.errors import BenchError, BusTimeout


@dataclass(frozen=True)
class LoadgenConfig:
    """Timing configuration for the loadgen agent."""

    poll_s: float = 1.0
    heartbeat_s: float = 10.0
    scrape_settle_s: float = 2.5
    ready_timeout_s: float | None = None
    ack_timeout_s: float | None = None
    sleep_fn: Callable[[float], None] = time.sleep
    monotonic_fn: Callable[[], float] = time.monotonic


def _wait_for_bus_object(
    bus: Bus,
    key: str,
    *,
    epoch: int,
    timeout_s: float,
    phase: str,
    unit_id: str | None,
    hb: HeartbeatWriter,
    config: LoadgenConfig,
) -> dict[str, Any]:
    deadline = config.monotonic_fn() + timeout_s
    while True:
        check_epoch_and_failure(bus, epoch)
        obj = bus.get_json(key)
        if obj is not None:
            if not isinstance(obj, dict):
                raise AgentFatalError(f"Expected JSON object at {key}, got {type(obj).__name__}", phase=phase)
            return obj
        hb.maybe_beat(phase, unit_id=unit_id)
        if config.monotonic_fn() >= deadline:
            raise BusTimeout(f"Timed out after {timeout_s}s waiting for {key}")
        config.sleep_fn(config.poll_s)


def _group_units_by_trial(job: dict[str, Any]) -> list[tuple[int, list[dict[str, Any]]]]:
    grouped: dict[int, list[dict[str, Any]]] = {}
    for unit in job["units"]:
        grouped.setdefault(int(unit["trial"]), []).append(unit)
    return [(trial, grouped[trial]) for trial in sorted(grouped)]


def _read_driver_response_sample(driver_dir: Path) -> dict[str, Any] | None:
    summary_path = driver_dir / "summary.json"
    if not summary_path.is_file():
        return None
    try:
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        sample = data.get("response_sample")
        return sample if isinstance(sample, dict) else None
    except (OSError, ValueError):
        return None


def run_loadgen(
    bus: Bus,
    *,
    job: dict[str, Any],
    epoch_doc: dict[str, Any],
    work_dir: Path,
    runtime: ContainerRuntime | None = None,
    services: AgentServices | None = None,
    config: LoadgenConfig | None = None,
) -> int:
    """Execute the contract 7.2 loadgen lifecycle for the given epoch."""
    cfg = config or LoadgenConfig()
    svc = services or default_services()
    epoch = int(epoch_doc["epoch"])
    run_id = str(job["run_id"])
    provider = str(job["provider"])
    net_cfg = job.get("network") or {}
    net_mode = str(net_cfg.get("mode") or ("host" if provider == "gcp" else "published"))
    ports_cfg = net_cfg.get("ports") or {}
    images = job.get("images") or {}
    limits = job.get("limits") or {}
    has_deps = bool(job.get("dependencies"))

    agent_log = AgentLog(bus, role="loadgen", epoch=epoch, log_path=work_dir / f"loadgen-e{epoch}.log")
    hb = HeartbeatWriter(
        bus, role="loadgen", epoch=epoch, interval_s=cfg.heartbeat_s, monotonic_fn=cfg.monotonic_fn, logger=agent_log.logger
    )
    rt = runtime or ContainerRuntime(run_id, role="loadgen", log=agent_log.logger)

    phase = "init"
    ne_handle = None
    prom_handle = None
    seq = 1
    dep_seq = 1
    active_unit: tuple[str, str] | None = None
    sut_shutdown_done = False
    dep_shutdown_done = not has_deps

    def enter_phase(next_phase: str, *, unit_id: str | None = None, detail: str | None = None) -> None:
        nonlocal phase
        phase = next_phase
        agent_log.logger.info("Phase: %s", next_phase)
        hb.maybe_beat(next_phase, unit_id=unit_id, detail=detail, force=True)
        agent_log.upload()

    def send_cmd_and_wait(
        verb: str, *, candidate: str | None, unit_id: str | None, timeout_s: float
    ) -> dict[str, Any]:
        nonlocal seq
        cur_seq = seq
        seq += 1
        bus.put_json(
            f"cmd/e{epoch}/{cur_seq:06d}.json",
            {"seq": cur_seq, "verb": verb, "candidate": candidate, "unit_id": unit_id},
        )
        return _wait_for_bus_object(
            bus, f"ack/e{epoch}/{cur_seq:06d}.json", epoch=epoch, timeout_s=timeout_s,
            phase=phase, unit_id=unit_id, hb=hb, config=cfg,
        )

    def send_dep_cmd_and_wait(verb: str, *, unit_id: str | None, timeout_s: float) -> dict[str, Any]:
        nonlocal dep_seq
        cur_seq = dep_seq
        dep_seq += 1
        bus.put_json(f"cmd/e{epoch}/dep-{cur_seq:06d}.json", {"seq": cur_seq, "verb": verb, "unit_id": unit_id})
        return _wait_for_bus_object(
            bus, f"ack/e{epoch}/dep-{cur_seq:06d}.json", epoch=epoch, timeout_s=timeout_s,
            phase=phase, unit_id=unit_id, hb=hb, config=cfg,
        )

    def best_effort_stop_peers() -> None:
        nonlocal active_unit, sut_shutdown_done, dep_shutdown_done
        try:
            if bus.exists("status/failed.json"):
                active_unit = None
                return
            if not sut_shutdown_done:
                if active_unit is not None:
                    cand_name, uid = active_unit
                    active_unit = None
                    send_cmd_and_wait("stop", candidate=cand_name, unit_id=uid, timeout_s=15.0)
                send_cmd_and_wait("shutdown", candidate=None, unit_id=None, timeout_s=15.0)
                sut_shutdown_done = True
            if not dep_shutdown_done:
                send_dep_cmd_and_wait("shutdown", unit_id=None, timeout_s=15.0)
                dep_shutdown_done = True
        except Exception:
            pass

    try:
        hb.start()
        enter_phase("prepare-host")
        host_tuning = svc.prepare_host(provider, log=agent_log.logger)
        facts = svc.collect_host_facts(provider, rt.version(), host_tuning)
        bus.put_json(f"hosts/e{epoch}/loadgen.json", facts)

        enter_phase("tools")
        ne_port = 0 if net_mode == "published" else int(ports_cfg.get("node_exporter", 9100))
        ne_handle = svc.start_node_exporter(
            run_id=run_id, role="loadgen", port=ne_port, provider=provider,
            image=images.get("node_exporter"), runtime=rt,
        )
        svc.ensure_driver_images(job, rt)

        enter_phase("wait-sut")
        ready_timeout = cfg.ready_timeout_s or max(600.0, float(limits.get("run_timeout_s", 5400)))
        if has_deps:
            _wait_for_bus_object(
                bus, f"dependency/ready-e{epoch}.json", epoch=epoch, timeout_s=ready_timeout,
                phase="wait-sut", unit_id=None, hb=hb, config=cfg,
            )
        sut_ready = _wait_for_bus_object(
            bus, f"sut/ready-e{epoch}.json", epoch=epoch, timeout_s=ready_timeout,
            phase="wait-sut", unit_id=None, hb=hb, config=cfg,
        )
        sut_facts = bus.get_json(f"hosts/e{epoch}/sut.json") or {}
        sut_instance_id = str(sut_ready.get("sut_instance_id") or sut_facts.get("instance_id") or "unknown")
        sut_host = str(sut_ready.get("host") or sut_facts.get("internal_ip") or "127.0.0.1")
        ready_ports = sut_ready.get("ports") or {}
        sut_node_port = int(ready_ports.get("node_exporter") or ports_cfg.get("node_exporter", 9100))
        sut_cgroup_port = int(ready_ports.get("cgroup_exporter") or ports_cfg.get("cgroup_exporter", 9101))

        prom_port = 0 if net_mode == "published" else int(ports_cfg.get("prometheus", 9090))
        targets = {
            "sut_node": f"{sut_host}:{sut_node_port}",
            "sut_cgroup": f"{sut_host}:{sut_cgroup_port}",
            "loadgen_node": f"{ne_handle.host}:{ne_handle.port}",
        }
        prom_handle = svc.start_prometheus(
            run_id=run_id, work_dir=work_dir, targets=targets, port=prom_port,
            provider=provider, scrape_interval_s=2, image=images.get("prometheus"), runtime=rt,
        )

        enter_phase("trials")
        scenarios_by_name = {str(s["name"]): s for s in job["scenarios"]}
        unit_timeout_s = float(limits.get("unit_timeout_s", 420))
        readiness_timeout = float((job["sut"].get("readiness") or {}).get("timeout_s", 60))
        ack_timeout = cfg.ack_timeout_s
        if ack_timeout is None:
            ack_timeout = max(readiness_timeout + 120.0, 360.0 if provider == "gcp" else unit_timeout_s)

        for trial, trial_units in _group_units_by_trial(job):
            trial_key = f"trials/t{trial}.json"
            if bus.exists(trial_key):
                agent_log.logger.info("Skipping completed trial %d (%s present)", trial, trial_key)
                continue

            for unit in trial_units:
                unit_id = str(unit["unit_id"])
                scenario_name = str(unit["scenario"])
                cand_name = str(unit["candidate"])
                scenario = scenarios_by_name[scenario_name]
                unit_deadline = cfg.monotonic_fn() + unit_timeout_s

                hb.maybe_beat("trials", unit_id=unit_id, detail=f"trial={trial}", force=True)

                if has_deps:
                    dep_ack = send_dep_cmd_and_wait("reset", unit_id=unit_id, timeout_s=ack_timeout)
                    if not dep_ack.get("ok"):
                        raise AgentFatalError(
                            f"Dependency reset failed for {unit_id}: {dep_ack.get('error')}",
                            phase="reset",
                        )

                start_ack = send_cmd_and_wait("start", candidate=cand_name, unit_id=unit_id, timeout_s=ack_timeout)
                if not start_ack.get("ok"):
                    raise AgentFatalError(
                        f"SUT start failed for {unit_id}: {start_ack.get('error')}",
                        phase="trials",
                        log_tail=str(start_ack.get("log_tail") or ""),
                    )
                active_unit = (cand_name, unit_id)

                target_port = int(start_ack.get("port") or job["sut"]["port"])
                target = {"scheme": "http", "host": sut_host, "port": target_port}
                unit_started_at = utc_now_iso()
                sample_start_ts = time.time() - 2.0

                conf_report, response_sample = run_conformance(
                    sut_host,
                    target_port,
                    list(job.get("conformance") or []),
                    scenario_request=scenario.get("request"),
                    run_id=run_id,
                )
                if not conf_report.ok:
                    best_effort_stop_peers()
                    raise AgentFatalError(f"Conformance failed for {unit_id}: {conf_report.error}", phase="conformance")

                idle_started_ts = time.time()
                sleep_with_heartbeat(
                    float(scenario.get("idle_sample_s", 0)),
                    hb, phase="idle_sample", unit_id=unit_id,
                    sleep_fn=cfg.sleep_fn, monotonic_fn=cfg.monotonic_fn,
                )
                idle_finished_ts = time.time()

                if cfg.monotonic_fn() >= unit_deadline:
                    best_effort_stop_peers()
                    raise AgentFatalError(f"Unit {unit_id} exceeded unit_timeout_s ({unit_timeout_s}s)", phase="load")

                load_started_at = utc_now_iso()
                hb.set_state("load", unit_id=unit_id)
                driver_dir = work_dir / "units" / f"e{epoch}" / unit_id / "driver"
                driver_dir.mkdir(parents=True, exist_ok=True)
                driver_dir.chmod(0o777)
                try:
                    svc.run_driver(scenario, target, driver_dir, job=job, runtime=rt)
                    svc.validate_driver_output(driver_dir)
                except Exception as exc:
                    best_effort_stop_peers()
                    raise AgentFatalError(f"Load driver failed for {unit_id}: {exc}", phase="load") from exc

                bus.put_file(f"units/e{epoch}/{unit_id}/driver/summary.json", driver_dir / "summary.json")
                bus.put_file(f"units/e{epoch}/{unit_id}/driver/intervals.jsonl", driver_dir / "intervals.jsonl")

                sleep_with_heartbeat(
                    cfg.scrape_settle_s, hb, phase="samples", unit_id=unit_id,
                    sleep_fn=cfg.sleep_fn, monotonic_fn=cfg.monotonic_fn,
                )
                sample_end_ts = time.time()
                host_raw = svc.collect_host_samples(prom_handle.url, sample_start_ts, sample_end_ts)
                bus.put_json(f"units/e{epoch}/{unit_id}/host_raw.json", host_raw)

                active_unit = None
                stop_ack = send_cmd_and_wait("stop", candidate=cand_name, unit_id=unit_id, timeout_s=ack_timeout)
                if not stop_ack.get("ok"):
                    raise AgentFatalError(f"SUT stop failed for {unit_id}: {stop_ack.get('error')}", phase="stop")

                finished_at = utc_now_iso()
                sample_dict = (
                    response_sample.to_dict() if response_sample is not None else _read_driver_response_sample(driver_dir)
                )
                unit_doc = {
                    "unit_id": unit_id,
                    "trial": trial,
                    "scenario": scenario_name,
                    "candidate": cand_name,
                    "epoch": epoch,
                    "sut_instance_id": sut_instance_id,
                    "started_at": unit_started_at,
                    "finished_at": finished_at,
                    "load_started_at": load_started_at,
                    "idle_started_ts": idle_started_ts,
                    "idle_finished_ts": idle_finished_ts,
                    "conformance": conf_report.to_dict(),
                    "response_sample": sample_dict,
                    "start": {
                        "started_at": start_ack.get("started_at"),
                        "startup_ms": start_ack.get("startup_ms"),
                        "cgroup": start_ack.get("cgroup"),
                    },
                    "stop": {
                        "exit_code": stop_ack.get("exit_code"),
                        "oom_killed": stop_ack.get("oom_killed"),
                        "restarts": stop_ack.get("restarts"),
                        "log_tail": stop_ack.get("log_tail"),
                    },
                    "status": "ok",
                }
                # Written last to mark unit as complete.
                bus.put_json(f"units/e{epoch}/{unit_id}/unit.json", unit_doc)

                sleep_with_heartbeat(
                    float(scenario.get("cooldown_s", 0)),
                    hb, phase="cooldown", unit_id=unit_id,
                    sleep_fn=cfg.sleep_fn, monotonic_fn=cfg.monotonic_fn,
                )

            bus.put_json(
                trial_key,
                {
                    "trial": trial,
                    "epoch": epoch,
                    "sut_instance_id": sut_instance_id,
                    "units": [str(u["unit_id"]) for u in trial_units],
                },
            )

        enter_phase("shutdown")
        shutdown_ack = send_cmd_and_wait("shutdown", candidate=None, unit_id=None, timeout_s=ack_timeout)
        sut_shutdown_done = True
        if not shutdown_ack.get("ok"):
            raise AgentFatalError(f"SUT shutdown failed: {shutdown_ack.get('error')}", phase="shutdown")

        if has_deps:
            dep_shutdown_ack = send_dep_cmd_and_wait("shutdown", unit_id=None, timeout_s=ack_timeout)
            dep_shutdown_done = True
            if not dep_shutdown_ack.get("ok"):
                raise AgentFatalError(f"Dependency shutdown failed: {dep_shutdown_ack.get('error')}", phase="shutdown")

        if prom_handle is not None:
            svc.stop_prometheus(prom_handle)
            prom_handle = None
        if ne_handle is not None:
            svc.stop_node_exporter(ne_handle)
            ne_handle = None
        rt.cleanup_run()

        bus.put_json("status/complete.json", {"epoch": epoch, "finished_at": utc_now_iso(), "trials": int(job["trials"])})
        return 0

    except EpochSupersededError as exc:
        agent_log.logger.warning("Stopping cleanly due to epoch change: %s", exc)
        return 1
    except BusTimeout as exc:
        agent_log.logger.error("Bus timeout in phase %s: %s", phase, exc)
        write_failed_status(bus, role="loadgen", epoch=epoch, phase=phase, error=str(exc), log_tail=agent_log.tail())
        return 1
    except AgentFatalError as exc:
        err_phase = exc.phase or phase
        agent_log.logger.error("Fatal error in phase %s: %s", err_phase, exc)
        best_effort_stop_peers()
        write_failed_status(
            bus, role="loadgen", epoch=epoch, phase=err_phase, error=str(exc), log_tail=exc.log_tail or agent_log.tail()
        )
        return 1
    except (BenchError, Exception) as exc:
        agent_log.logger.exception("Unhandled error in phase %s: %s", phase, exc)
        best_effort_stop_peers()
        write_failed_status(bus, role="loadgen", epoch=epoch, phase=phase, error=str(exc), log_tail=agent_log.tail())
        return 1
    finally:
        hb.stop()
        if prom_handle is not None:
            try:
                svc.stop_prometheus(prom_handle)
            except Exception:
                pass
        if ne_handle is not None:
            try:
                svc.stop_node_exporter(ne_handle)
            except Exception:
                pass
        try:
            rt.cleanup_run()
        except Exception:
            pass
        agent_log.upload()
        agent_log.close()
