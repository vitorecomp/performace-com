"""Shared agent lifecycle helpers: logging, background heartbeats, epoch checks, service wiring."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable

from helpers.agent.host import collect_host_facts, drop_page_cache, prepare_host
from helpers.agent.native import (
    alloc_free_port,
    build_native,
    inspect_native,
    start_native_unit,
    stop_native_unit,
)
from helpers.common.bus import Bus
from helpers.common.errors import BenchError


class AgentFatalError(BenchError):
    """Unfixable failure that should write `status/failed.json` and exit 1."""

    def __init__(self, message: str, *, phase: str = "agent", log_tail: str = "", hint: str | None = None) -> None:
        super().__init__(message, hint=hint)
        self.phase = phase
        self.log_tail = log_tail


class EpochSupersededError(BenchError):
    """Raised when `control/epoch.json` moves to a newer epoch during execution."""


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 `YYYY-MM-DDTHH:MM:SSZ` format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AgentLog:
    """File + stderr logger that uploads `logs/<role>-e<E>.log` on phase transitions and exit."""

    def __init__(self, bus: Bus, *, role: str, epoch: int, log_path: Path) -> None:
        self.bus = bus
        self.role = role
        self.epoch = epoch
        self.log_path = log_path
        self.log_key = f"logs/{role}-e{epoch}.log"

        log_path.parent.mkdir(parents=True, exist_ok=True)
        logger_name = f"perfbench.agent.{role}.e{epoch}.{id(self)}"
        self.logger = logging.getLogger(logger_name)
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False

        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ")
        self._file_handler = logging.FileHandler(log_path, encoding="utf-8")
        self._file_handler.setFormatter(fmt)
        self._stream_handler = logging.StreamHandler()
        self._stream_handler.setFormatter(fmt)
        self.logger.addHandler(self._file_handler)
        self.logger.addHandler(self._stream_handler)

    def upload(self) -> None:
        """Flush local log file and upload to the bus (best-effort)."""
        try:
            self._file_handler.flush()
            self.bus.put_file(self.log_key, self.log_path)
        except Exception as exc:
            self.logger.warning("Failed uploading %s: %s", self.log_key, exc)

    def tail(self, lines: int = 100) -> str:
        """Return the last `lines` lines from the local log file."""
        try:
            self._file_handler.flush()
            content = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(content[-lines:])
        except OSError:
            return ""

    def close(self) -> None:
        """Close file and stream handlers."""
        for handler in (self._file_handler, self._stream_handler):
            self.logger.removeHandler(handler)
            handler.close()


class HeartbeatWriter:
    """Thread-safe `heartbeat/<role>.json` writer with optional background beat thread."""

    def __init__(
        self,
        bus: Bus,
        *,
        role: str,
        epoch: int,
        interval_s: float = 10.0,
        monotonic_fn: Callable[[], float] = time.monotonic,
        logger: logging.Logger | None = None,
    ) -> None:
        self.bus = bus
        self.role = role
        self.epoch = epoch
        self.interval_s = interval_s
        self._monotonic = monotonic_fn
        self._log = logger
        self._last_sent: float | None = None
        self.key = f"heartbeat/{role}.json"
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._phase = "init"
        self._unit_id: str | None = None
        self._detail: str | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the background heartbeat thread (no-op if already running)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"perfbench-hb-{self.role}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        """Stop the background heartbeat thread cleanly."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None

    def _run_loop(self) -> None:
        while not self._stop_event.wait(timeout=max(0.01, self.interval_s)):
            self._write_snapshot()

    def _write_snapshot(self) -> bool:
        with self._state_lock:
            payload = {
                "ts": utc_now_iso(),
                "epoch": self.epoch,
                "phase": self._phase,
                "unit_id": self._unit_id,
                "detail": self._detail,
            }
        with self._write_lock:
            try:
                self.bus.put_json(self.key, payload)
                with self._state_lock:
                    self._last_sent = self._monotonic()
                return True
            except Exception as exc:
                if self._log is not None:
                    self._log.warning("Heartbeat write failed: %s", exc)
                return False

    def set_state(
        self,
        phase: str,
        *,
        unit_id: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Update current phase/unit/detail read by the background heartbeat thread."""
        with self._state_lock:
            self._phase = phase
            self._unit_id = unit_id
            self._detail = detail

    def maybe_beat(
        self,
        phase: str,
        *,
        unit_id: str | None = None,
        detail: str | None = None,
        force: bool = False,
    ) -> bool:
        with self._state_lock:
            self._phase = phase
            self._unit_id = unit_id
            self._detail = detail
            due = force or self._last_sent is None or (self._monotonic() - self._last_sent) >= self.interval_s
        if not due:
            return False
        return self._write_snapshot()


def write_failed_status(
    bus: Bus,
    *,
    role: str,
    epoch: int,
    phase: str,
    error: str,
    log_tail: str = "",
) -> None:
    """Write `status/failed.json` if absent so the first root cause is preserved."""
    payload = {
        "role": role,
        "epoch": epoch,
        "phase": phase,
        "error": error,
        "log_tail": log_tail,
    }
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    bus.put_bytes("status/failed.json", raw, if_absent=True)


def check_epoch_and_failure(bus: Bus, expected_epoch: int) -> None:
    """Raise `EpochSupersededError` or `AgentFatalError` if run state changed externally."""
    failed = bus.get_json("status/failed.json")
    if isinstance(failed, dict):
        raise AgentFatalError(
            f"Run aborted by {failed.get('role', 'peer')}: {failed.get('error', 'unknown error')}",
            phase=str(failed.get("phase") or "external"),
            log_tail=str(failed.get("log_tail") or ""),
        )
    epoch_doc = bus.get_json("control/epoch.json")
    if isinstance(epoch_doc, dict) and int(epoch_doc.get("epoch", expected_epoch)) != expected_epoch:
        raise EpochSupersededError(
            f"Epoch changed from {expected_epoch} to {epoch_doc.get('epoch')}"
        )


def sleep_with_heartbeat(
    duration_s: float,
    hb: HeartbeatWriter,
    *,
    phase: str,
    unit_id: str | None = None,
    detail: str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    step_s: float = 1.0,
) -> None:
    """Sleep `duration_s` while emitting periodic heartbeats."""
    if duration_s <= 0:
        return
    hb.set_state(phase, unit_id=unit_id, detail=detail)
    deadline = monotonic_fn() + duration_s
    while True:
        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            break
        sleep_fn(min(remaining, step_s))
        hb.maybe_beat(phase, unit_id=unit_id, detail=detail)


@dataclass
class AgentServices:
    """External telemetry, driver, and host operations injected into agents."""

    start_node_exporter: Callable[..., Any]
    stop_node_exporter: Callable[..., None]
    start_cgroup_exporter: Callable[..., Any]
    stop_cgroup_exporter: Callable[..., None]
    start_prometheus: Callable[..., Any]
    stop_prometheus: Callable[..., None]
    collect_host_samples: Callable[..., dict[str, Any]]
    ensure_driver_images: Callable[..., dict[str, str]]
    run_driver: Callable[..., None]
    validate_driver_output: Callable[..., None]
    prepare_host: Callable[..., dict[str, Any]] = prepare_host
    drop_page_cache: Callable[..., bool] = drop_page_cache
    collect_host_facts: Callable[..., dict[str, Any]] = collect_host_facts
    build_native: Callable[..., Any] = build_native
    start_native_unit: Callable[..., Any] = start_native_unit
    inspect_native: Callable[..., Any] = inspect_native
    stop_native_unit: Callable[..., Any] = stop_native_unit
    alloc_free_port: Callable[[], int] = alloc_free_port


def default_services() -> AgentServices:
    """Load real telemetry and load-driver implementations lazily."""
    from helpers.load.drivers import ensure_driver_images, run_driver, validate_driver_output
    from helpers.telemetry.collect import collect_host_samples
    from helpers.telemetry.exporters import (
        start_cgroup_exporter,
        start_node_exporter,
        stop_cgroup_exporter,
        stop_node_exporter,
    )
    from helpers.telemetry.prometheus import start_prometheus, stop_prometheus

    return AgentServices(
        start_node_exporter=start_node_exporter,
        stop_node_exporter=stop_node_exporter,
        start_cgroup_exporter=start_cgroup_exporter,
        stop_cgroup_exporter=stop_cgroup_exporter,
        start_prometheus=start_prometheus,
        stop_prometheus=stop_prometheus,
        collect_host_samples=collect_host_samples,
        ensure_driver_images=ensure_driver_images,
        run_driver=run_driver,
        validate_driver_output=validate_driver_output,
    )
