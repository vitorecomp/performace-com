"""SUT host agent (`python3 -m helpers.agent sut --bus <url>`)."""

from __future__ import annotations

from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import time
from typing import Any, Callable

from helpers.common.bus import Bus
from helpers.agent.common import (
    AgentFatalError,
    AgentLog,
    AgentServices,
    EpochSupersededError,
    HeartbeatWriter,
    check_epoch_and_failure,
    default_services,
    utc_now_iso,
    write_failed_status,
)
from helpers.agent.containers import ContainerError, ContainerHandle, ContainerRuntime
from helpers.agent.host import GCP_NOFILE_LIMIT


@dataclass(frozen=True)
class SutConfig:
    """Timing configuration for the SUT agent."""

    idle_poll_s: float = 1.0
    running_poll_s: float = 5.0
    readiness_poll_s: float = 0.05
    heartbeat_s: float = 10.0
    sleep_fn: Callable[[float], None] = time.sleep
    monotonic_fn: Callable[[], float] = time.monotonic


@dataclass
class _ActiveCandidate:
    unit_id: str
    candidate: str
    handle: ContainerHandle
    port: int


def _resolve_context_dir(bundle_root: Path, raw_context: str) -> Path:
    path = Path(raw_context)
    if path.is_absolute():
        return path
    candidate = bundle_root / path
    if candidate.exists():
        return candidate
    return Path.cwd() / path


def _write_pointer_atomic(pointer_path: Path, candidate: str, cgroup_path: str) -> None:
    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = pointer_path.with_name(f".{pointer_path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps({"candidate": candidate, "cgroup": cgroup_path}) + "\n", encoding="utf-8")
    os.replace(tmp, pointer_path)


def _probe_http_once(port: int, path: str, timeout_s: float = 1.0) -> int | None:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout_s)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        resp.read()
        return resp.status
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def _wait_for_readiness(
    runtime: ContainerRuntime,
    handle: ContainerHandle,
    *,
    port: int,
    path: str,
    expected_status: int,
    timeout_s: float,
    start_monotonic: float,
    config: SutConfig,
) -> float:
    deadline = start_monotonic + timeout_s
    polls = 0
    while True:
        status = _probe_http_once(port, path)
        if status == expected_status:
            return (config.monotonic_fn() - start_monotonic) * 1000.0
        polls += 1
        if polls == 1 or polls % 10 == 0:
            info = runtime.inspect(handle.container_id)
            if not info.running:
                raise ContainerError(
                    f"Candidate container {handle.name!r} exited early with code {info.exit_code} (oom_killed={info.oom_killed})"
                )
        if config.monotonic_fn() >= deadline:
            raise ContainerError(
                f"Candidate {handle.name!r} failed readiness GET {path} == {expected_status} on 127.0.0.1:{port} within {timeout_s}s"
            )
        config.sleep_fn(config.readiness_poll_s)


def _build_or_pull_candidates(
    job: dict[str, Any],
    *,
    provider: str,
    runtime: ContainerRuntime,
    bundle_root: Path,
    hb: HeartbeatWriter,
) -> dict[str, dict[str, Any]]:
    slug = str(job["benchmark"]["slug"])
    ready: dict[str, dict[str, Any]] = {}
    for cand in job["candidates"]:
        name = str(cand["name"])
        hb.maybe_beat("build", detail=name, force=True)
        if cand.get("image"):
            pull_res = runtime.pull(str(cand["image"]), if_missing=(provider == "local"))
            ready[name] = {
                "image": pull_res.image,
                "image_size_bytes": pull_res.image_size_bytes,
                "build_seconds": round(pull_res.pull_seconds, 3),
            }
        elif cand.get("build"):
            build_cfg = cand["build"]
            ctx_dir = _resolve_context_dir(bundle_root, str(build_cfg["context"]))
            dockerfile = str(build_cfg.get("dockerfile") or "Dockerfile")
            build_res = runtime.build(ctx_dir, slug=slug, name=name, dockerfile=dockerfile)
            ready[name] = {
                "image": build_res.image,
                "image_size_bytes": build_res.image_size_bytes,
                "build_seconds": round(build_res.build_seconds, 3),
            }
        else:
            raise AgentFatalError(f"Candidate {name!r} has neither image nor build", phase="build")
    return ready


def run_sut(
    bus: Bus,
    *,
    job: dict[str, Any],
    epoch_doc: dict[str, Any],
    work_dir: Path,
    bundle_root: Path,
    runtime: ContainerRuntime | None = None,
    services: AgentServices | None = None,
    config: SutConfig | None = None,
) -> int:
    """Execute the contract 7.1 SUT lifecycle for the given epoch."""
    cfg = config or SutConfig()
    svc = services or default_services()
    epoch = int(epoch_doc["epoch"])
    run_id = str(job["run_id"])
    provider = str(job["provider"])
    net_cfg = job.get("network") or {}
    net_mode = str(net_cfg.get("mode") or ("host" if provider == "gcp" else "published"))
    ports_cfg = net_cfg.get("ports") or {}
    images = job.get("images") or {}
    limits = job.get("limits") or {}

    agent_log = AgentLog(bus, role="sut", epoch=epoch, log_path=work_dir / f"sut-e{epoch}.log")
    hb = HeartbeatWriter(
        bus,
        role="sut",
        epoch=epoch,
        interval_s=cfg.heartbeat_s,
        monotonic_fn=cfg.monotonic_fn,
        logger=agent_log.logger,
    )
    rt = runtime or ContainerRuntime(run_id, role="sut", log=agent_log.logger)

    phase = "init"
    ne_handle = None
    cg_handle = None
    active: _ActiveCandidate | None = None
    pointer_path = work_dir / "cgroup_pointer.json"

    def enter_phase(next_phase: str, *, detail: str | None = None) -> None:
        nonlocal phase
        phase = next_phase
        agent_log.logger.info("Phase: %s", next_phase)
        hb.maybe_beat(next_phase, detail=detail, force=True)
        agent_log.upload()

    try:
        enter_phase("prepare-host")
        host_tuning = svc.prepare_host(provider, log=agent_log.logger)
        facts = svc.collect_host_facts(provider, rt.version(), host_tuning)
        bus.put_json(f"hosts/e{epoch}/sut.json", facts)

        enter_phase("exporters")
        pointer_path.unlink(missing_ok=True)
        ne_port = 0 if net_mode == "published" else int(ports_cfg.get("node_exporter", 9100))
        ne_handle = svc.start_node_exporter(
            run_id=run_id,
            role="sut",
            port=ne_port,
            provider=provider,
            image=images.get("node_exporter"),
            runtime=rt,
        )
        cg_port = 0 if net_mode == "published" else int(ports_cfg.get("cgroup_exporter", 9101))
        cg_host = "127.0.0.1" if net_mode == "published" else "0.0.0.0"
        cg_handle = svc.start_cgroup_exporter(pointer_path=pointer_path, port=cg_port, host=cg_host)

        enter_phase("build")
        candidates_by_name = {str(c["name"]): c for c in job["candidates"]}
        built = _build_or_pull_candidates(job, provider=provider, runtime=rt, bundle_root=bundle_root, hb=hb)

        ready_payload = {
            "epoch": epoch,
            "sut_instance_id": facts["instance_id"],
            "host": "127.0.0.1" if net_mode == "published" else facts["internal_ip"],
            "ports": {"node_exporter": int(ne_handle.port), "cgroup_exporter": int(cg_handle.port)},
            "candidates": built,
        }
        bus.put_json(f"sut/ready-e{epoch}.json", ready_payload)

        enter_phase("serve")
        sut_cfg = job["sut"]
        sut_port = int(sut_cfg["port"])
        resources = sut_cfg.get("resources") or {}
        readiness = sut_cfg.get("readiness") or {}
        sut_env = {str(k): str(v) for k, v in (sut_cfg.get("env") or {}).items()}
        run_deadline = cfg.monotonic_fn() + float(limits.get("run_timeout_s", 5400))

        seq = 1
        while True:
            poll_s = cfg.running_poll_s if active is not None else cfg.idle_poll_s
            cfg.sleep_fn(poll_s)

            # While a candidate is running, do strictly one cheap command poll per cycle (+ 10s heartbeat).
            cmd = bus.get_json(f"cmd/e{epoch}/{seq:06d}.json")
            hb.maybe_beat("serve", unit_id=active.unit_id if active else None)

            if cmd is None:
                if active is None:
                    check_epoch_and_failure(bus, epoch)
                if cfg.monotonic_fn() >= run_deadline:
                    raise AgentFatalError("SUT exceeded run_timeout_s waiting for command", phase="serve")
                continue

            if not isinstance(cmd, dict) or int(cmd.get("seq", -1)) != seq:
                raise AgentFatalError(f"Invalid command at seq {seq}: {cmd!r}", phase="serve")

            verb = str(cmd.get("verb") or "")
            if verb == "start":
                cand_name = str(cmd["candidate"])
                unit_id = str(cmd["unit_id"])
                if active is not None:
                    msg = f"Cannot start {unit_id}: candidate {active.unit_id} is still running"
                    bus.put_json(f"ack/e{epoch}/{seq:06d}.json", {"seq": seq, "ok": False, "error": msg})
                    raise AgentFatalError(msg, phase="serve")
                if cand_name not in candidates_by_name or cand_name not in built:
                    msg = f"Unknown candidate {cand_name!r}"
                    bus.put_json(f"ack/e{epoch}/{seq:06d}.json", {"seq": seq, "ok": False, "error": msg})
                    raise AgentFatalError(msg, phase="serve")

                cand_cfg = candidates_by_name[cand_name]
                merged_env = {**sut_env, **{str(k): str(v) for k, v in (cand_cfg.get("env") or {}).items()}}
                svc.drop_page_cache(provider)

                t_start = cfg.monotonic_fn()
                handle: ContainerHandle | None = None
                try:
                    handle = rt.run_detached(
                        str(built[cand_name]["image"]),
                        name=f"sut-e{epoch}-{unit_id}",
                        env=merged_env,
                        cpus=float(resources["cpus"]) if resources.get("cpus") is not None else None,
                        memory_mb=int(resources["memory_mb"]) if resources.get("memory_mb") is not None else None,
                        nofile=GCP_NOFILE_LIMIT,
                        network="host" if net_mode == "host" else "bridge",
                        publish=None if net_mode == "host" else {sut_port: 0},
                    )
                    if handle.pid <= 0:
                        info = rt.inspect(handle.container_id)
                        if not info.running:
                            raise ContainerError(
                                f"Candidate container {handle.name!r} exited early with code {info.exit_code} "
                                f"(oom_killed={info.oom_killed})"
                            )
                    if net_mode == "host":
                        target_port = sut_port
                    else:
                        if sut_port not in handle.ports:
                            raise ContainerError(
                                f"Container {handle.name!r} did not publish port {sut_port}; got ports={handle.ports}"
                            )
                        target_port = int(handle.ports[sut_port])
                    if handle.cgroup_path:
                        _write_pointer_atomic(pointer_path, cand_name, handle.cgroup_path)
                    startup_ms = _wait_for_readiness(
                        rt,
                        handle,
                        port=target_port,
                        path=str(readiness.get("path", "/")),
                        expected_status=int(readiness.get("status", 200)),
                        timeout_s=float(readiness.get("timeout_s", 60)),
                        start_monotonic=t_start,
                        config=cfg,
                    )
                except Exception as exc:
                    pointer_path.unlink(missing_ok=True)
                    tail = ""
                    if handle is not None:
                        stop_res = rt.stop_and_remove(handle.container_id, ignore_missing=True)
                        tail = stop_res.log_tail if stop_res else ""
                    bus.put_json(
                        f"ack/e{epoch}/{seq:06d}.json",
                        {"seq": seq, "ok": False, "error": str(exc), "log_tail": tail},
                    )
                    raise AgentFatalError(f"SUT start failed for {unit_id}: {exc}", phase="serve", log_tail=tail) from exc

                active = _ActiveCandidate(unit_id=unit_id, candidate=cand_name, handle=handle, port=target_port)
                ack: dict[str, Any] = {
                    "seq": seq,
                    "ok": True,
                    "error": None,
                    "started_at": utc_now_iso(),
                    "startup_ms": round(startup_ms, 3),
                    "cgroup": handle.cgroup_path,
                }
                if net_mode == "published":
                    ack["port"] = target_port
                bus.put_json(f"ack/e{epoch}/{seq:06d}.json", ack)
                seq += 1

            elif verb == "stop":
                unit_id = str(cmd.get("unit_id") or "")
                if active is None or active.unit_id != unit_id:
                    msg = f"Stop requested for {unit_id!r}, active={active.unit_id if active else None!r}"
                    bus.put_json(f"ack/e{epoch}/{seq:06d}.json", {"seq": seq, "ok": False, "error": msg})
                    raise AgentFatalError(msg, phase="serve")
                pointer_path.unlink(missing_ok=True)
                stop_res = rt.stop_and_remove(active.handle.container_id)
                assert stop_res is not None
                active = None
                bus.put_json(
                    f"ack/e{epoch}/{seq:06d}.json",
                    {
                        "seq": seq,
                        "ok": True,
                        "error": None,
                        "exit_code": stop_res.exit_code,
                        "oom_killed": stop_res.oom_killed,
                        "restarts": stop_res.restarts,
                        "log_tail": stop_res.log_tail,
                    },
                )
                seq += 1

            elif verb == "shutdown":
                enter_phase("shutdown")
                pointer_path.unlink(missing_ok=True)
                if active is not None:
                    rt.stop_and_remove(active.handle.container_id, ignore_missing=True)
                    active = None
                if cg_handle is not None:
                    svc.stop_cgroup_exporter(cg_handle)
                    cg_handle = None
                if ne_handle is not None:
                    svc.stop_node_exporter(ne_handle)
                    ne_handle = None
                rt.cleanup_run()
                bus.put_json(f"ack/e{epoch}/{seq:06d}.json", {"seq": seq, "ok": True, "error": None})
                return 0

            else:
                msg = f"Unknown command verb {verb!r}"
                bus.put_json(f"ack/e{epoch}/{seq:06d}.json", {"seq": seq, "ok": False, "error": msg})
                raise AgentFatalError(msg, phase="serve")

    except EpochSupersededError as exc:
        agent_log.logger.warning("Stopping cleanly due to epoch change: %s", exc)
        return 0
    except AgentFatalError as exc:
        err_phase = exc.phase or phase
        agent_log.logger.error("Fatal error in phase %s: %s", err_phase, exc)
        tail = exc.log_tail or agent_log.tail()
        write_failed_status(bus, role="sut", epoch=epoch, phase=err_phase, error=str(exc), log_tail=tail)
        return 1
    except Exception as exc:
        agent_log.logger.exception("Unhandled error in phase %s: %s", phase, exc)
        write_failed_status(bus, role="sut", epoch=epoch, phase=phase, error=str(exc), log_tail=agent_log.tail())
        return 1
    finally:
        pointer_path.unlink(missing_ok=True)
        if active is not None:
            try:
                rt.stop_and_remove(active.handle.container_id, ignore_missing=True)
            except Exception:
                pass
        if cg_handle is not None:
            try:
                svc.stop_cgroup_exporter(cg_handle)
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
