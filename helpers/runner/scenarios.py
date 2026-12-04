"""Load and validate workload/scenarios.yaml, ramp expansion, and smoke profile."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from helpers.common.errors import ManifestError
from helpers.common.ids import validate_name
from helpers.runner.schema_utils import (
    load_yaml_dict,
    parse_request_spec,
    req_dict,
    req_int,
    req_num,
    req_str,
    resolve_safe_relpath,
    validate_digest_image,
)

VALID_DRIVERS = ("ramp-http", "k6", "custom")
_OVERRIDE_KEYS = (
    "driver",
    "interval_s",
    "settle_s",
    "think_time_ms",
    "think_time_jitter",
    "request_timeout_ms",
    "idle_sample_s",
    "cooldown_s",
    "warmup",
    "slo",
)


@dataclass(frozen=True)
class ScenarioSpec:
    """One scenario entry from workload/scenarios.yaml."""

    name: str
    title: str
    description: str
    overrides: dict[str, Any]
    stages: tuple[dict[str, Any], ...]
    request: dict[str, Any] | None = None
    script: str | None = None
    image: str | None = None
    command: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SmokeProfileSpec:
    """Parsed profiles.smoke block from workload/scenarios.yaml."""

    defaults: dict[str, Any]
    stages: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class ScenariosManifest:
    """Parsed and validated benchmarks/<slug>/workload/scenarios.yaml."""

    defaults: dict[str, Any]
    scenarios: tuple[ScenarioSpec, ...]
    smoke: SmokeProfileSpec
    path: Path


def expand_stages(raw_stages: Any, *, ctx: str) -> tuple[dict[str, Any], ...]:
    """Expand a ramp spec or explicit list into concrete stages."""
    if isinstance(raw_stages, dict):
        if set(raw_stages.keys()) != {"ramp"}:
            raise ManifestError(f"{ctx}.stages mapping must contain only 'ramp'")
        ramp = req_dict(raw_stages, "ramp", f"{ctx}.stages")
        from_c = req_int(ramp, "from_clients", f"{ctx}.stages.ramp", min_val=1)
        to_c = req_int(ramp, "to_clients", f"{ctx}.stages.ramp", min_val=1)
        steps = req_int(ramp, "steps", f"{ctx}.stages.ramp", min_val=1)
        duration_s = req_num(ramp, "duration_s", f"{ctx}.stages.ramp", strictly_positive=True)
        if steps == 1:
            return ({"clients": from_c, "duration_s": duration_s},)
        return tuple(
            {"clients": int(round(from_c + i * (to_c - from_c) / (steps - 1))), "duration_s": duration_s}
            for i in range(steps)
        )
    if isinstance(raw_stages, list) and raw_stages:
        return tuple(
            {
                "clients": req_int(item, "clients", f"{ctx}.stages[{idx}]", min_val=1),
                "duration_s": req_num(item, "duration_s", f"{ctx}.stages[{idx}]", strictly_positive=True),
            }
            for idx, item in enumerate(raw_stages)
            if isinstance(item, dict) or _raise_stage_type(f"{ctx}.stages[{idx}]")
        )
    raise ManifestError(f"{ctx}.stages must be a ramp mapping or non-empty stage list")


def _raise_stage_type(ctx: str) -> bool:
    raise ManifestError(f"{ctx} must be a mapping")


def validate_scenario_cfg(
    cfg: Mapping[str, Any], stages: Sequence[Mapping[str, Any]], ctx: str
) -> dict[str, Any]:
    """Validate merged scenario settings and stage duration constraints."""
    driver = req_str(cfg, "driver", ctx)
    if driver not in VALID_DRIVERS:
        raise ManifestError(f"{ctx}.driver must be one of {VALID_DRIVERS}, got {driver!r}")
    interval_s = req_num(cfg, "interval_s", ctx, strictly_positive=True)
    settle_s = req_num(cfg, "settle_s", ctx, min_val=0.0)
    think_ms = req_num(cfg, "think_time_ms", ctx, min_val=0.0)
    jitter = req_num(cfg, "think_time_jitter", ctx, min_val=0.0)
    if jitter > 1.0:
        raise ManifestError(f"{ctx}.think_time_jitter must be <= 1.0, got {jitter!r}")
    timeout_ms = req_int(cfg, "request_timeout_ms", ctx, min_val=1)
    idle_s = req_num(cfg, "idle_sample_s", ctx, min_val=0.0)
    cooldown_s = req_num(cfg, "cooldown_s", ctx, min_val=0.0)
    warmup = req_dict(cfg, "warmup", ctx)
    w_clients = req_int(warmup, "clients", f"{ctx}.warmup", min_val=1)
    w_dur = req_num(warmup, "duration_s", f"{ctx}.warmup", min_val=0.0)
    slo = req_dict(cfg, "slo", ctx)
    p99_ms = req_num(slo, "p99_ms", f"{ctx}.slo", strictly_positive=True)
    max_err = req_num(slo, "max_error_rate", f"{ctx}.slo", min_val=0.0)
    if max_err > 1.0:
        raise ManifestError(f"{ctx}.slo.max_error_rate must be <= 1.0")

    min_stage_dur = settle_s + 2.0 * interval_s
    for idx, st in enumerate(stages):
        if float(st["duration_s"]) < min_stage_dur:
            raise ManifestError(
                f"{ctx}.stages[{idx}].duration_s ({st['duration_s']}s) must be >= "
                f"settle_s + 2 * interval_s ({min_stage_dur}s)"
            )
    return {
        "driver": driver,
        "interval_s": interval_s,
        "settle_s": settle_s,
        "think_time_ms": think_ms,
        "think_time_jitter": jitter,
        "request_timeout_ms": timeout_ms,
        "idle_sample_s": idle_s,
        "cooldown_s": cooldown_s,
        "warmup": {"clients": w_clients, "duration_s": w_dur},
        "slo": {"p99_ms": p99_ms, "max_error_rate": max_err},
    }


def extract_overrides(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {k: raw[k] for k in _OVERRIDE_KEYS if k in raw}


def scenario_unit_duration_s(resolved: Mapping[str, Any]) -> float:
    """Compute nominal load/telemetry duration of one unit for a resolved scenario."""
    return (
        float(resolved["idle_sample_s"])
        + float(resolved["warmup"]["duration_s"])
        + sum(float(st["duration_s"]) for st in resolved["stages"])
        + float(resolved["cooldown_s"])
    )


def load_scenarios_manifest(path: Path, *, benchmark_dir: Path | None = None) -> ScenariosManifest:
    """Load and validate workload/scenarios.yaml."""
    raw = load_yaml_dict(path, "scenarios")
    ctx = str(path)
    defaults = req_dict(raw, "defaults", ctx)
    scenarios_raw = raw.get("scenarios")
    if not isinstance(scenarios_raw, list) or not scenarios_raw:
        raise ManifestError(f"{ctx}: 'scenarios' must be a non-empty list")

    profiles = req_dict(raw, "profiles", ctx)
    smoke_raw = req_dict(profiles, "smoke", f"{ctx}.profiles")
    smoke_defaults = extract_overrides(
        req_dict(smoke_raw, "defaults", f"{ctx}.profiles.smoke") if "defaults" in smoke_raw else {}
    )
    smoke_stages = expand_stages(smoke_raw.get("stages"), ctx=f"{ctx}.profiles.smoke")

    seen: set[str] = set()
    parsed: list[ScenarioSpec] = []
    for idx, entry in enumerate(scenarios_raw):
        sctx = f"{ctx}.scenarios[{idx}]"
        if not isinstance(entry, dict):
            raise ManifestError(f"{sctx} must be a mapping")
        name = validate_name(req_str(entry, "name", sctx), kind="scenario")
        if name in seen:
            raise ManifestError(f"{sctx}: duplicate scenario name {name!r}")
        seen.add(name)
        title = req_str(entry, "title", sctx)
        description = req_str(entry, "description", sctx)
        overrides = extract_overrides(entry)
        stages = expand_stages(entry.get("stages"), ctx=sctx)

        validated_full = validate_scenario_cfg({**defaults, **overrides}, stages, sctx)
        driver = validated_full["driver"]

        req_spec: dict[str, Any] | None = None
        if "request" in entry and entry["request"] is not None:
            req_spec = parse_request_spec(entry["request"], sctx, benchmark_dir=benchmark_dir)
        elif driver == "ramp-http":
            raise ManifestError(f"{sctx}: driver 'ramp-http' requires 'request'")

        script: str | None = None
        if driver == "k6":
            script = req_str(entry, "script", sctx)
            if benchmark_dir is not None:
                script_path = resolve_safe_relpath(benchmark_dir, script, ctx=f"{sctx}.script")
                if not script_path.is_file():
                    raise ManifestError(f"{sctx}.script not found: {script_path}")

        image: str | None = None
        command: tuple[str, ...] | None = None
        if driver == "custom":
            image = validate_digest_image(entry.get("image"), f"{sctx}.image")
            cmd_raw = entry.get("command")
            if not isinstance(cmd_raw, list) or not cmd_raw or not all(isinstance(x, str) for x in cmd_raw):
                raise ManifestError(f"{sctx}: driver 'custom' requires non-empty string list 'command'")
            command = tuple(cmd_raw)

        smoke_cfg = validate_scenario_cfg({**defaults, **overrides, **smoke_defaults}, smoke_stages, f"{sctx} (smoke)")
        smoke_cfg["stages"] = list(smoke_stages)
        smoke_dur = scenario_unit_duration_s(smoke_cfg)
        if smoke_dur >= 30.0:
            raise ManifestError(
                f"{ctx}.profiles.smoke for scenario {name!r} takes {smoke_dur:.1f}s (must be < 30s)"
            )

        parsed.append(
            ScenarioSpec(
                name=name,
                title=title,
                description=description,
                overrides=overrides,
                stages=stages,
                request=req_spec,
                script=script,
                image=image,
                command=command,
            )
        )

    return ScenariosManifest(
        defaults=defaults,
        scenarios=tuple(parsed),
        smoke=SmokeProfileSpec(defaults=smoke_defaults, stages=smoke_stages),
        path=path,
    )
