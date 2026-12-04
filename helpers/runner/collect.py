"""Collect completed trial outputs from a run bus using trial markers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from helpers.common.bus import Bus
from helpers.common.errors import BenchError
from helpers.common.jsonio import read_jsonl, write_json
from helpers.runner.schema_utils import import_feature_module


@dataclass(frozen=True)
class CollectedRun:
    """Normalized units and host/trial provenance collected from a bus."""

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


def collect_from_bus(
    bus: Bus,
    job: Mapping[str, Any],
    work_dir: Path,
    *,
    build_unit_fn: Callable[..., dict[str, Any]] | None = None,
) -> CollectedRun:
    """Collect only the valid units named by trial markers trials/t<N>.json."""
    trials_count = int(job["trials"])
    collected_dir = work_dir / "collected"
    collected_dir.mkdir(parents=True, exist_ok=True)
    export_fn = build_unit_fn or _load_build_unit()

    trials_meta: list[dict[str, Any]] = []
    unit_refs: list[tuple[int, str]] = []
    for trial_num in range(1, trials_count + 1):
        marker_key = f"trials/t{trial_num}.json"
        marker = bus.get_json(marker_key)
        if not isinstance(marker, dict):
            raise BenchError(
                f"Missing trial marker {marker_key!r} on bus",
                hint="The run did not finish all trials cleanly.",
            )
        write_json(collected_dir / marker_key, marker, indent=2)
        epoch = int(marker["epoch"])
        trials_meta.append(
            {
                "trial": int(marker.get("trial", trial_num)),
                "epoch": epoch,
                "sut_instance_id": str(marker.get("sut_instance_id", "")),
            }
        )
        raw_units = marker.get("units")
        if not isinstance(raw_units, list):
            raise BenchError(f"Invalid units list in {marker_key}")
        for entry in raw_units:
            uid = str(entry["unit_id"]) if isinstance(entry, dict) else str(entry)
            unit_refs.append((epoch, uid))

    epoch_obj = bus.get_json("control/epoch.json")
    last_epoch = max(
        [t["epoch"] for t in trials_meta]
        + ([int(epoch_obj["epoch"])] if isinstance(epoch_obj, dict) and "epoch" in epoch_obj else [1])
    )

    hosts: dict[str, dict[str, Any]] = {}
    for role in job.get("topology", {}).get("hosts", {}):
        host_data = bus.get_json(f"hosts/e{last_epoch}/{role}.json")
        if isinstance(host_data, dict):
            hosts[role] = host_data
            write_json(collected_dir / f"hosts/e{last_epoch}/{role}.json", host_data, indent=2)

    candidate_build: dict[str, dict[str, Any]] = {}
    ready_data = bus.get_json(f"sut/ready-e{last_epoch}.json")
    if isinstance(ready_data, dict):
        write_json(collected_dir / f"sut/ready-e{last_epoch}.json", ready_data, indent=2)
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
        prefix = f"units/e{epoch}/{uid}"
        unit_meta = bus.get_json(f"{prefix}/unit.json")
        if not isinstance(unit_meta, dict):
            raise BenchError(f"Missing {prefix}/unit.json named by trial marker")
        drv_summary = bus.get_json(f"{prefix}/driver/summary.json")
        if not isinstance(drv_summary, dict):
            raise BenchError(f"Missing {prefix}/driver/summary.json")
        intervals_path = collected_dir / f"{prefix}/driver/intervals.jsonl"
        if not bus.get_file(f"{prefix}/driver/intervals.jsonl", intervals_path):
            raise BenchError(f"Missing {prefix}/driver/intervals.jsonl")
        host_raw = bus.get_json(f"{prefix}/host_raw.json")
        if not isinstance(host_raw, dict):
            raise BenchError(f"Missing {prefix}/host_raw.json")

        write_json(collected_dir / f"{prefix}/unit.json", unit_meta, indent=2)
        write_json(collected_dir / f"{prefix}/driver/summary.json", drv_summary, indent=2)
        write_json(collected_dir / f"{prefix}/host_raw.json", host_raw, indent=2)
        intervals = read_jsonl(intervals_path)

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
                hint="Inspect collected host_raw.json and Prometheus/exporter logs.",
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
