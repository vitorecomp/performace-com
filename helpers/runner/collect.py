"""Two-phase bus collection: download all raw files first, then normalize from disk."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from helpers.common.bus import Bus, FileBus
from helpers.common.errors import BenchError
from helpers.common.jsonio import read_json, read_jsonl, write_json
from helpers.runner.schema_utils import import_feature_module

DIAGNOSTIC_PREFIXES: tuple[str, ...] = (
    "logs/",
    "status/",
    "heartbeat/",
    "hosts/",
    "control/",
    "sut/",
)


@dataclass(frozen=True)
class CollectedRun:
    """Normalized units and host/trial provenance collected from a bus or disk cache."""

    units: list[dict[str, Any]]
    hosts: dict[str, dict[str, Any]]
    trials: list[dict[str, Any]]
    candidate_build: dict[str, dict[str, Any]]
    epochs: int


def _load_build_unit() -> Callable[..., dict[str, Any]]:
    mod = import_feature_module(
        "helpers.telemetry.export",
        "collect",
        missing_self_hint="Ensure helpers/telemetry is integrated before collecting results.",
    )
    try:
        return getattr(mod, "build_unit")
    except AttributeError as exc:
        raise BenchError(f"Missing build_unit in 'helpers.telemetry.export': {exc}.") from exc


def download_bus_diagnostics(
    bus: Bus,
    work_dir: Path,
    *,
    log: logging.Logger | None = None,
) -> list[str]:
    """Download diagnostic bus prefixes into work_dir/bus/ without raising on errors."""
    bus_out_dir = (work_dir / "bus").resolve()
    if isinstance(bus, FileBus) and bus.root == bus_out_dir:
        return []
    bus_out_dir.mkdir(parents=True, exist_ok=True)
    saved: list[str] = []
    for prefix in DIAGNOSTIC_PREFIXES:
        try:
            keys = bus.list(prefix)
        except Exception as exc:
            if log is not None:
                log.warning("Failed to list diagnostic prefix %r: %s", prefix, exc)
            continue
        for key in keys:
            dest = (bus_out_dir / key).resolve()
            if not dest.is_relative_to(bus_out_dir):
                continue
            try:
                if bus.get_file(key, dest):
                    saved.append(key)
            except Exception as exc:
                if log is not None:
                    log.warning("Failed to download diagnostic key %r: %s", key, exc)
    return saved


def _read_trial_unit_ids(marker: Mapping[str, Any], marker_key: str) -> list[str]:
    raw_units = marker.get("units")
    if not isinstance(raw_units, list):
        raise BenchError(f"Invalid units list in {marker_key}")
    return [str(entry["unit_id"]) if isinstance(entry, dict) else str(entry) for entry in raw_units]


def has_complete_collected_cache(job: Mapping[str, Any], work_dir: Path) -> bool:
    """Return True if all trial markers and their raw unit files exist under work_dir/collected/."""
    collected_dir = work_dir / "collected"
    trials_count = int(job.get("trials", 1))
    if trials_count < 1:
        return False
    for trial_num in range(1, trials_count + 1):
        mp = collected_dir / f"trials/t{trial_num}.json"
        if not mp.is_file():
            return False
        marker = read_json(mp)
        if not isinstance(marker, dict):
            return False
        epoch = int(marker["epoch"])
        for uid in _read_trial_unit_ids(marker, str(mp)):
            upref = collected_dir / f"units/e{epoch}/{uid}"
            for fname in ("unit.json", "driver/summary.json", "driver/intervals.jsonl", "host_raw.json"):
                if not (upref / fname).is_file():
                    return False
    return True


def download_run_raw_files(bus: Bus, job: Mapping[str, Any], work_dir: Path) -> Path:
    """Phase 1: download all raw files named by trial markers and host metadata to collected/."""
    trials_count = int(job["trials"])
    collected_dir = work_dir / "collected"
    collected_dir.mkdir(parents=True, exist_ok=True)
    missing: list[str] = []

    unit_refs: list[tuple[int, str]] = []
    epochs_seen: list[int] = [1]

    for trial_num in range(1, trials_count + 1):
        marker_key = f"trials/t{trial_num}.json"
        marker = bus.get_json(marker_key)
        if not isinstance(marker, dict):
            missing.append(marker_key)
            continue
        write_json(collected_dir / marker_key, marker, indent=2)
        epoch = int(marker["epoch"])
        epochs_seen.append(epoch)
        for uid in _read_trial_unit_ids(marker, marker_key):
            unit_refs.append((epoch, uid))

    epoch_obj = bus.get_json("control/epoch.json")
    if isinstance(epoch_obj, dict) and "epoch" in epoch_obj:
        write_json(collected_dir / "control/epoch.json", epoch_obj, indent=2)
        epochs_seen.append(int(epoch_obj["epoch"]))
    last_epoch = max(epochs_seen)

    for role in job.get("topology", {}).get("hosts", {}):
        host_key = f"hosts/e{last_epoch}/{role}.json"
        host_data = bus.get_json(host_key)
        if isinstance(host_data, dict):
            write_json(collected_dir / host_key, host_data, indent=2)

    for epoch_num in sorted(set(epochs_seen)):
        ready_key = f"sut/ready-e{epoch_num}.json"
        ready_data = bus.get_json(ready_key)
        if isinstance(ready_data, dict):
            write_json(collected_dir / ready_key, ready_data, indent=2)

    for epoch, uid in unit_refs:
        prefix = f"units/e{epoch}/{uid}"
        for rel_name in ("unit.json", "driver/summary.json", "driver/intervals.jsonl", "host_raw.json"):
            key = f"{prefix}/{rel_name}"
            if not bus.get_file(key, collected_dir / key):
                missing.append(key)

    if missing:
        raise BenchError(
            f"Incomplete bus outputs (missing {len(missing)} object(s)): {', '.join(missing[:5])}",
            hint="Inspect downloaded artifacts in .bench_work/runs/<run_id>/collected/ and bus/.",
        )
    return collected_dir


def normalize_collected_run(
    job: Mapping[str, Any],
    work_dir: Path,
    *,
    build_unit_fn: Callable[..., dict[str, Any]] | None = None,
) -> CollectedRun:
    """Phase 2: normalize units strictly from on-disk files in work_dir/collected/."""
    collected_dir = work_dir / "collected"
    trials_count = int(job["trials"])
    export_fn = build_unit_fn or _load_build_unit()

    trials_meta: list[dict[str, Any]] = []
    unit_refs: list[tuple[int, str]] = []
    epochs_seen: list[int] = [1]

    for trial_num in range(1, trials_count + 1):
        marker_key = f"trials/t{trial_num}.json"
        marker_path = collected_dir / marker_key
        if not marker_path.is_file():
            raise BenchError(
                f"Missing trial marker {marker_path}",
                hint="The run did not finish all trials cleanly.",
            )
        marker = read_json(marker_path)
        if not isinstance(marker, dict):
            raise BenchError(f"Invalid trial marker JSON in {marker_path}")
        epoch = int(marker["epoch"])
        epochs_seen.append(epoch)
        trials_meta.append(
            {
                "trial": int(marker.get("trial", trial_num)),
                "epoch": epoch,
                "sut_instance_id": str(marker.get("sut_instance_id", "")),
            }
        )
        for uid in _read_trial_unit_ids(marker, marker_key):
            unit_refs.append((epoch, uid))

    epoch_path = collected_dir / "control/epoch.json"
    if epoch_path.is_file():
        epoch_obj = read_json(epoch_path)
        if isinstance(epoch_obj, dict) and "epoch" in epoch_obj:
            epochs_seen.append(int(epoch_obj["epoch"]))
    last_epoch = max(epochs_seen)

    hosts: dict[str, dict[str, Any]] = {}
    for role in job.get("topology", {}).get("hosts", {}):
        host_path = collected_dir / f"hosts/e{last_epoch}/{role}.json"
        if host_path.is_file():
            host_data = read_json(host_path)
            if isinstance(host_data, dict):
                hosts[role] = host_data

    candidate_build: dict[str, dict[str, Any]] = {}
    ready_path = collected_dir / f"sut/ready-e{last_epoch}.json"
    if ready_path.is_file():
        ready_data = read_json(ready_path)
        if isinstance(ready_data, dict):
            raw_cands = ready_data.get("candidates")
            if isinstance(raw_cands, dict):
                candidate_build = {str(k): dict(v) for k, v in raw_cands.items() if isinstance(v, dict)}
            else:
                for cand in job.get("candidates", []):
                    cname = str(cand["name"])
                    if isinstance(ready_data.get(cname), dict):
                        candidate_build[cname] = dict(ready_data[cname])

    scen_by_name = {str(s["name"]): s for s in job["scenarios"]}
    sut_vcpus = int(hosts.get("sut", {}).get("vcpus") or job["sut"]["resources"]["cpus"])
    strict = job.get("provider") == "gcp"

    normalized_units: list[dict[str, Any]] = []
    for epoch, uid in unit_refs:
        prefix = collected_dir / f"units/e{epoch}/{uid}"
        for req_name in ("unit.json", "driver/summary.json", "driver/intervals.jsonl", "host_raw.json"):
            if not (prefix / req_name).is_file():
                raise BenchError(f"Missing collected raw file: {prefix / req_name}")

        unit_meta = read_json(prefix / "unit.json")
        drv_summary = read_json(prefix / "driver/summary.json")
        intervals = read_jsonl(prefix / "driver/intervals.jsonl")
        host_raw = read_json(prefix / "host_raw.json")
        if not isinstance(unit_meta, dict) or not isinstance(drv_summary, dict) or not isinstance(host_raw, dict):
            raise BenchError(f"Invalid collected JSON structure in {prefix}")

        scenario_cfg = scen_by_name[str(unit_meta["scenario"])]
        try:
            built = export_fn(
                unit_meta,
                drv_summary,
                intervals,
                host_raw,
                scenario_cfg,
                sut_vcpus=sut_vcpus,
                strict=strict,
            )
        except ValueError as exc:
            raise BenchError(
                f"Failed to normalize unit {uid!r}: {exc}",
                hint="Raw outputs are preserved under .bench_work/runs/<run_id>/collected/; re-run `./bench collect <run_id>` after inspection.",
            ) from exc
        if "response_sample" not in built:
            built["response_sample"] = unit_meta.get("response_sample") or drv_summary.get("response_sample")
        normalized_units.append(built)

    return CollectedRun(
        units=normalized_units,
        hosts=hosts,
        trials=trials_meta,
        candidate_build=candidate_build,
        epochs=last_epoch,
    )


def collect_from_bus(
    bus: Bus,
    job: Mapping[str, Any],
    work_dir: Path,
    *,
    build_unit_fn: Callable[..., dict[str, Any]] | None = None,
) -> CollectedRun:
    """Download all raw files named by trial markers first, then normalize from disk."""
    download_run_raw_files(bus, job, work_dir)
    return normalize_collected_run(job, work_dir, build_unit_fn=build_unit_fn)
