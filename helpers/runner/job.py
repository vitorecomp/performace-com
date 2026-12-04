"""Resolve benchmark and scenario manifests into job.json payloads."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from helpers.common.errors import BenchError, ManifestError
from helpers.common.ids import unit_id
from helpers.common.jsonio import read_json
from helpers.runner.scenarios import (
    ScenariosManifest,
    scenario_unit_duration_s,
    validate_scenario_cfg,
)
from helpers.runner.schema_utils import SCHEMA_VERSION

if TYPE_CHECKING:
    from helpers.runner.manifest import BenchmarkManifest

_STANDARD_NETWORK_PORTS = {
    "sut": 8080,
    "node_exporter": 9100,
    "cgroup_exporter": 9101,
    "prometheus": 9090,
    "driver_metrics": 9102,
}


def check_conformance_coverage(
    benchmark: BenchmarkManifest, scenarios: ScenariosManifest
) -> list[str]:
    """Return scenario names whose request is not covered by benchmark.conformance."""
    covered = {(c["request"]["method"].upper(), c["request"]["path"]) for c in benchmark.conformance}
    return [
        scen.name
        for scen in scenarios.scenarios
        if scen.request is not None
        and (scen.request["method"].upper(), scen.request["path"]) not in covered
    ]


def load_tool_images(
    repo_root: Path,
    *,
    images_path: Path | None = None,
    allow_missing: bool = False,
) -> dict[str, str]:
    """Load pinned tool image references from helpers/telemetry/images.json."""
    target = images_path or (repo_root / "helpers" / "telemetry" / "images.json")
    if not target.is_file():
        if allow_missing:
            return {}
        raise BenchError(
            f"Missing tool images manifest: {target}",
            hint="Ensure helpers/telemetry/images.json exists with pinned images.",
        )
    data = read_json(target)
    if not isinstance(data, dict):
        raise BenchError(f"{target} must contain a JSON object mapping tool names to digests")
    return {str(k): str(v) for k, v in data.items()}


def resolve_job(
    benchmark: BenchmarkManifest,
    scenarios: ScenariosManifest,
    *,
    run_id: str,
    provider: str,
    profile: str = "full",
    trials: int = 1,
    git_commit: str = "0" * 40,
    git_dirty: bool = False,
    scenario_filter: Sequence[str] | None = None,
    candidate_filter: Sequence[str] | None = None,
    images: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
    allow_missing_images: bool = False,
    network_ports: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Resolve benchmark + scenarios + run options into a job.json payload."""
    if provider not in ("gcp", "local"):
        raise BenchError(f"Unsupported provider {provider!r}; expected 'gcp' or 'local'")
    if profile not in ("full", "smoke"):
        raise BenchError(f"Unsupported profile {profile!r}; expected 'full' or 'smoke'")
    if isinstance(trials, bool) or trials < 1:
        raise BenchError(f"trials must be >= 1, got {trials!r}")

    uncovered = check_conformance_coverage(benchmark, scenarios)
    if uncovered:
        raise ManifestError(
            f"Scenario request(s) missing conformance check: {', '.join(uncovered)}",
            hint="Add a matching conformance entry in benchmark.yaml for each scenario request.",
        )

    all_cands = list(benchmark.candidates)
    if candidate_filter:
        known = {c.name for c in all_cands}
        unknown = [name for name in candidate_filter if name not in known]
        if unknown:
            raise BenchError(f"Unknown candidate(s): {', '.join(unknown)}")
        wanted = set(candidate_filter)
        all_cands = [c for c in all_cands if c.name in wanted]

    all_scens = list(scenarios.scenarios)
    if scenario_filter:
        known_s = {s.name for s in all_scens}
        unknown_s = [name for name in scenario_filter if name not in known_s]
        if unknown_s:
            raise BenchError(f"Unknown scenario(s): {', '.join(unknown_s)}")
        wanted_s = set(scenario_filter)
        all_scens = [s for s in all_scens if s.name in wanted_s]

    resolved_scenarios: list[dict[str, Any]] = []
    max_unit_s = 0.0
    for scen in all_scens:
        merged = {**scenarios.defaults, **scen.overrides}
        if profile == "smoke":
            merged.update(scenarios.smoke.defaults)
            stages = [dict(st) for st in scenarios.smoke.stages]
        else:
            stages = [dict(st) for st in scen.stages]
        cfg = validate_scenario_cfg(merged, stages, f"scenario {scen.name!r}")
        entry: dict[str, Any] = {
            "name": scen.name,
            "title": scen.title,
            "description": scen.description,
            "driver": cfg["driver"],
            "warmup": cfg["warmup"],
            "stages": stages,
            "think_time_ms": cfg["think_time_ms"],
            "think_time_jitter": cfg["think_time_jitter"],
            "request_timeout_ms": cfg["request_timeout_ms"],
            "interval_s": cfg["interval_s"],
            "settle_s": cfg["settle_s"],
            "idle_sample_s": cfg["idle_sample_s"],
            "cooldown_s": cfg["cooldown_s"],
            "slo": cfg["slo"],
        }
        if scen.request is not None:
            entry["request"] = {
                "method": scen.request["method"],
                "path": scen.request["path"],
                "headers": dict(scen.request["headers"]),
                "body_b64": scen.request["body_b64"],
            }
        if scen.script is not None:
            entry["script"] = scen.script
        if scen.image is not None:
            entry["image"] = scen.image
        if scen.command is not None:
            entry["command"] = list(scen.command)
        max_unit_s = max(max_unit_s, scenario_unit_duration_s(entry))
        resolved_scenarios.append(entry)

    units: list[dict[str, Any]] = []
    for trial in range(1, trials + 1):
        shift = (trial - 1) % len(all_cands)
        order = all_cands[shift:] + all_cands[:shift]
        for scen_dict in resolved_scenarios:
            for cand in order:
                units.append(
                    {
                        "unit_id": unit_id(trial, scen_dict["name"], cand.name),
                        "trial": trial,
                        "scenario": scen_dict["name"],
                        "candidate": cand.name,
                    }
                )

    candidates_out: list[dict[str, Any]] = []
    is_native = benchmark.sut["execution"] == "native"
    for cand in all_cands:
        build_spec: dict[str, Any] | None = None
        if cand.source is not None:
            ctx_rel = f"benchmarks/{benchmark.slug}/{cand.source}".rstrip("/")
            if is_native:
                build_spec = {
                    "context": ctx_rel,
                    "dockerfile": None,
                    "build_script": "build.sh",
                    "run_script": "run.sh",
                }
            else:
                build_spec = {"context": ctx_rel, "dockerfile": "Dockerfile"}
        candidates_out.append(
            {
                "name": cand.name,
                "display_name": cand.display_name,
                "language": cand.language,
                "language_version": cand.language_version,
                "framework": cand.framework,
                "framework_version": cand.framework_version,
                "color": cand.color,
                "env": dict(cand.env),
                "tuning": dict(cand.tuning),
                "build": build_spec,
                "image": cand.image,
            }
        )

    tool_images = (
        dict(images)
        if images is not None
        else load_tool_images(
            repo_root or benchmark.benchmark_dir.parent.parent,
            allow_missing=allow_missing_images,
        )
    )
    ports = dict(_STANDARD_NETWORK_PORTS)
    ports["sut"] = int(benchmark.sut["port"])
    if network_ports:
        ports.update({str(k): int(v) for k, v in network_ports.items()})

    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "provider": provider,
        "profile": profile,
        "git": {"commit": git_commit, "dirty": git_dirty},
        "trials": trials,
        "benchmark": {
            "slug": benchmark.slug,
            "title": benchmark.title,
            "summary": benchmark.summary,
            "question": benchmark.question,
            "tags": list(benchmark.tags),
            "inspired_by": benchmark.inspired_by,
        },
        "topology": benchmark.topology,
        "sut": benchmark.sut,
        "candidates": candidates_out,
        "dependencies": list(benchmark.dependencies),
        "conformance": [
            {
                "name": c["name"],
                "request": {
                    "method": c["request"]["method"],
                    "path": c["request"]["path"],
                    "headers": dict(c["request"]["headers"]),
                    "body_b64": c["request"]["body_b64"],
                },
                "expect": dict(c["expect"]),
            }
            for c in benchmark.conformance
        ],
        "parity": list(benchmark.parity),
        "scenarios": resolved_scenarios,
        "units": units,
        "network": {
            "mode": "host" if provider == "gcp" else "published",
            "ports": ports,
        },
        "images": tool_images,
        "limits": {
            "unit_timeout_s": max(420, int(max_unit_s) + 180),
            "run_timeout_s": 5400,
        },
    }
