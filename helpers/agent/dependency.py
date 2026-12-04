"""Dependency host agent (`python3 -m helpers.agent dependency --bus <url>`, contract 7.4)."""

from __future__ import annotations

from dataclasses import dataclass
import http.client
from pathlib import Path
import socket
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
    write_failed_status,
)
from helpers.agent.containers import ContainerError, ContainerHandle, ContainerRuntime
from helpers.common.bus import Bus


@dataclass(frozen=True)
class DependencyConfig:
    """Timing configuration for the `dependency` agent."""

    idle_poll_s: float = 1.0
    readiness_poll_s: float = 0.1
    readiness_timeout_s: float = 60.0
    heartbeat_s: float = 10.0
    sleep_fn: Callable[[float], None] = time.sleep
    monotonic_fn: Callable[[], float] = time.monotonic


@dataclass
class _StartedDep:
    name: str
    handle: ContainerHandle
    reset_command: list[str]
    host: str
    port: int
    container_host: str
    container_port: int


def _probe_tcp(port: int, timeout_s: float = 1.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _probe_http(port: int, path: str, timeout_s: float = 1.0) -> bool:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout_s)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        resp.read()
        return 200 <= resp.status < 400
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _wait_dep_ready(
    runtime: ContainerRuntime,
    handle: ContainerHandle,
    *,
    dep_name: str,
    readiness: dict[str, Any],
    net_mode: str,
    config: DependencyConfig,
) -> None:
    if "tcp" in readiness:
        raw_port = int(readiness["tcp"])
        probe_port = raw_port if net_mode == "host" else int(handle.ports[raw_port])
        probe_fn = lambda: _probe_tcp(probe_port)
    elif "http" in readiness:
        http_cfg = readiness["http"]
        raw_port = int(http_cfg["port"])
        path = str(http_cfg.get("path", "/"))
        probe_port = raw_port if net_mode == "host" else int(handle.ports[raw_port])
        probe_fn = lambda: _probe_http(probe_port, path)
    else:
        raise AgentFatalError(f"Invalid readiness config for dependency {dep_name!r}: {readiness!r}", phase="start")

    timeout_s = float(readiness.get("timeout_s", config.readiness_timeout_s))
    deadline = config.monotonic_fn() + timeout_s
    polls = 0
    while True:
        if probe_fn():
            return
        polls += 1
        if polls == 1 or polls % 10 == 0:
            info = runtime.inspect(handle.container_id)
            if not info.running:
                raise ContainerError(
                    f"Dependency {dep_name!r} ({handle.name}) exited early with code {info.exit_code}"
                )
        if config.monotonic_fn() >= deadline:
            raise ContainerError(
                f"Dependency {dep_name!r} failed readiness check within {timeout_s}s"
            )
        config.sleep_fn(config.readiness_poll_s)


def _readiness_ports(dep: dict[str, Any]) -> dict[int, int]:
    ports: set[int] = {int(dep["port"])}
    readiness = dep.get("readiness") or {}
    if "tcp" in readiness:
        ports.add(int(readiness["tcp"]))
    elif "http" in readiness and isinstance(readiness["http"], dict):
        ports.add(int(readiness["http"]["port"]))
    return {p: 0 for p in sorted(ports)}


def run_dependency(
    bus: Bus,
    *,
    job: dict[str, Any],
    epoch_doc: dict[str, Any],
    work_dir: Path,
    runtime: ContainerRuntime | None = None,
    services: AgentServices | None = None,
    config: DependencyConfig | None = None,
) -> int:
    """Execute the contract 7.4 `dependency` host agent lifecycle."""
    cfg = config or DependencyConfig()
    svc = services or default_services()
    epoch = int(epoch_doc["epoch"])
    run_id = str(job["run_id"])
    provider = str(job["provider"])
    net_cfg = job.get("network") or {}
    net_mode = str(net_cfg.get("mode") or ("host" if provider == "gcp" else "published"))
    ports_cfg = net_cfg.get("ports") or {}
    images = job.get("images") or {}
    limits = job.get("limits") or {}

    agent_log = AgentLog(bus, role="dependency", epoch=epoch, log_path=work_dir / f"dependency-e{epoch}.log")
    hb = HeartbeatWriter(
        bus,
        role="dependency",
        epoch=epoch,
        interval_s=cfg.heartbeat_s,
        monotonic_fn=cfg.monotonic_fn,
        logger=agent_log.logger,
    )
    rt = runtime or ContainerRuntime(run_id, role="dependency", log=agent_log.logger)

    phase = "init"
    ne_handle = None
    started_deps: list[_StartedDep] = []
    dep_network: str | None = None

    def enter_phase(next_phase: str, *, detail: str | None = None) -> None:
        nonlocal phase
        phase = next_phase
        agent_log.logger.info("Phase: %s", next_phase)
        hb.maybe_beat(next_phase, detail=detail, force=True)
        agent_log.upload()

    try:
        hb.start()
        enter_phase("prepare-host")
        host_tuning = svc.prepare_host(provider, log=agent_log.logger)
        facts = svc.collect_host_facts(provider, rt.version(), host_tuning)
        bus.put_json(f"hosts/e{epoch}/dependency.json", facts)

        enter_phase("exporters")
        ne_port = 0 if net_mode == "published" else int(ports_cfg.get("node_exporter", 9100))
        ne_handle = svc.start_node_exporter(
            run_id=run_id,
            role="dependency",
            port=ne_port,
            provider=provider,
            image=images.get("node_exporter"),
            runtime=rt,
        )

        enter_phase("start")
        deps = list(job.get("dependencies") or [])
        if net_mode == "published" and deps:
            dep_network = rt.ensure_network("net")

        for dep in deps:
            dep_name = str(dep["name"])
            dep_image = str(dep["image"])
            dep_port = int(dep["port"])
            hb.set_state("start", detail=dep_name)
            rt.pull(dep_image, if_missing=(provider == "local"))
            publish = None if net_mode == "host" else _readiness_ports(dep)
            handle = rt.run_detached(
                dep_image,
                name=f"dep-e{epoch}-{dep_name}",
                env={str(k): str(v) for k, v in (dep.get("env") or {}).items()},
                network="host" if net_mode == "host" else (dep_network or "bridge"),
                network_aliases=[dep_name] if dep_network else None,
                publish=publish,
            )
            _wait_dep_ready(
                rt,
                handle,
                dep_name=dep_name,
                readiness=dict(dep.get("readiness") or {}),
                net_mode=net_mode,
                config=cfg,
            )
            pub_port = dep_port if net_mode == "host" else int(handle.ports[dep_port])
            host_addr = "127.0.0.1" if net_mode == "published" else str(facts["internal_ip"])
            container_host = dep_name if net_mode == "published" else str(facts["internal_ip"])
            started_deps.append(
                _StartedDep(
                    name=dep_name,
                    handle=handle,
                    reset_command=[str(x) for x in (dep.get("reset") or {}).get("command", [])],
                    host=host_addr,
                    port=pub_port,
                    container_host=container_host,
                    container_port=dep_port,
                )
            )

        ready_payload: dict[str, Any] = {
            "epoch": epoch,
            "dependency_instance_id": facts["instance_id"],
            "host": "127.0.0.1" if net_mode == "published" else facts["internal_ip"],
            "ports": {"node_exporter": int(ne_handle.port)},
            "services": {
                d.name: {
                    "host": d.host,
                    "port": d.port,
                    "container_host": d.container_host,
                    "container_port": d.container_port,
                }
                for d in started_deps
            },
        }
        if dep_network is not None:
            ready_payload["network"] = dep_network
        bus.put_json(f"dependency/ready-e{epoch}.json", ready_payload)

        enter_phase("serve")
        run_deadline = cfg.monotonic_fn() + float(limits.get("run_timeout_s", 5400))
        seq = 1
        while True:
            cfg.sleep_fn(cfg.idle_poll_s)
            cmd = bus.get_json(f"cmd/e{epoch}/dep-{seq:06d}.json")
            hb.maybe_beat("serve")

            if cmd is None:
                check_epoch_and_failure(bus, epoch)
                if cfg.monotonic_fn() >= run_deadline:
                    raise AgentFatalError("Dependency agent exceeded run_timeout_s", phase="serve")
                continue

            if not isinstance(cmd, dict) or int(cmd.get("seq", -1)) != seq:
                raise AgentFatalError(f"Invalid dependency command at seq {seq}: {cmd!r}", phase="serve")

            verb = str(cmd.get("verb") or "")
            ack_key = f"ack/e{epoch}/dep-{seq:06d}.json"
            if verb == "reset":
                unit_id = cmd.get("unit_id")
                hb.set_state("reset", unit_id=str(unit_id) if unit_id else None)
                for dep_entry in started_deps:
                    if not dep_entry.reset_command:
                        continue
                    res = rt.exec(dep_entry.handle.container_id, dep_entry.reset_command, timeout_s=60.0)
                    if res.exit_code != 0:
                        msg = f"Reset command failed for {dep_entry.name!r} (exit={res.exit_code}): {res.stderr.strip() or res.stdout.strip()}"
                        write_failed_status(
                            bus, role="dependency", epoch=epoch, phase="reset", error=msg, log_tail=agent_log.tail()
                        )
                        bus.put_json(ack_key, {"seq": seq, "ok": False, "error": msg})
                        raise AgentFatalError(msg, phase="reset")
                bus.put_json(ack_key, {"seq": seq, "ok": True, "error": None})
                seq += 1
            elif verb == "shutdown":
                enter_phase("shutdown")
                for dep_entry in started_deps:
                    rt.stop_and_remove(dep_entry.handle.container_id, ignore_missing=True)
                started_deps.clear()
                if ne_handle is not None:
                    svc.stop_node_exporter(ne_handle)
                    ne_handle = None
                rt.cleanup_run()
                if dep_network is not None:
                    rt.remove_own_networks()
                    dep_network = None
                bus.put_json(ack_key, {"seq": seq, "ok": True, "error": None})
                return 0
            else:
                msg = f"Unknown dependency command verb {verb!r}"
                write_failed_status(
                    bus, role="dependency", epoch=epoch, phase="serve", error=msg, log_tail=agent_log.tail()
                )
                bus.put_json(ack_key, {"seq": seq, "ok": False, "error": msg})
                raise AgentFatalError(msg, phase="serve")

    except EpochSupersededError as exc:
        agent_log.logger.warning("Stopping cleanly due to epoch change: %s", exc)
        return 0
    except AgentFatalError as exc:
        err_phase = exc.phase or phase
        agent_log.logger.error("Fatal error in phase %s: %s", err_phase, exc)
        write_failed_status(
            bus, role="dependency", epoch=epoch, phase=err_phase, error=str(exc), log_tail=exc.log_tail or agent_log.tail()
        )
        return 1
    except Exception as exc:
        agent_log.logger.exception("Unhandled error in phase %s: %s", phase, exc)
        write_failed_status(bus, role="dependency", epoch=epoch, phase=phase, error=str(exc), log_tail=agent_log.tail())
        return 1
    finally:
        hb.stop()
        for dep_entry in started_deps:
            try:
                rt.stop_and_remove(dep_entry.handle.container_id, ignore_missing=True)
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
        if dep_network is not None:
            try:
                rt.remove_own_networks()
            except Exception:
                pass
        agent_log.upload()
        agent_log.close()
