"""Load and validate benchmark.yaml (re-exporting scenario and job resolution APIs)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from helpers.common.errors import ManifestError
from helpers.common.ids import validate_name
from helpers.runner.job import check_conformance_coverage, load_tool_images, resolve_job
from helpers.runner.scenarios import (
    VALID_DRIVERS,
    ScenarioSpec,
    ScenariosManifest,
    SmokeProfileSpec,
    expand_stages,
    load_scenarios_manifest,
    scenario_unit_duration_s,
)
from helpers.runner.schema_utils import (
    DIGEST_RE,
    SCHEMA_VERSION,
    SHA256_RE,
    load_yaml_dict,
    machine_type_capacity,
    parse_request_spec,
    req_dict,
    req_int,
    req_num,
    req_str,
    resolve_safe_relpath,
    str_dict,
    validate_digest_image,
)

__all__ = [
    "BenchmarkManifest",
    "CandidateSpec",
    "DIGEST_RE",
    "REQUIRED_PARITY_IDS",
    "SCHEMA_VERSION",
    "SHA256_RE",
    "ScenarioSpec",
    "ScenariosManifest",
    "SmokeProfileSpec",
    "VALID_ARCHES",
    "VALID_DRIVERS",
    "VALID_EXECUTIONS",
    "VALID_TOPOLOGIES",
    "check_conformance_coverage",
    "expand_stages",
    "load_benchmark_manifest",
    "load_scenarios_manifest",
    "load_tool_images",
    "machine_type_capacity",
    "resolve_job",
    "resolve_safe_relpath",
    "scenario_unit_duration_s",
]

REQUIRED_PARITY_IDS = ("build", "concurrency", "resources", "workload", "tuning")
VALID_TOPOLOGIES = ("vm-pair", "vm-tier")
VALID_ARCHES = ("amd64", "arm64")
VALID_EXECUTIONS = ("container", "native")


@dataclass(frozen=True)
class CandidateSpec:
    """One candidate entry from benchmark.yaml."""

    name: str
    display_name: str
    language: str
    language_version: str
    framework: str
    framework_version: str
    color: str | None
    source: str | None
    image: str | None
    env: dict[str, str] = field(default_factory=dict)
    tuning: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BenchmarkManifest:
    """Parsed and validated benchmarks/<slug>/benchmark.yaml."""

    slug: str
    title: str
    summary: str
    question: str
    tags: tuple[str, ...]
    inspired_by: str | None
    topology: dict[str, Any]
    sut: dict[str, Any]
    candidates: tuple[CandidateSpec, ...]
    dependencies: tuple[dict[str, Any], ...]
    conformance: tuple[dict[str, Any], ...]
    parity: tuple[dict[str, Any], ...]
    path: Path

    @property
    def benchmark_dir(self) -> Path:
        return self.path.parent


def _parse_topology(raw: dict[str, Any], ctx: str) -> dict[str, Any]:
    topo = req_dict(raw, "topology", ctx)
    kind = req_str(topo, "kind", f"{ctx}.topology")
    if kind not in VALID_TOPOLOGIES:
        raise ManifestError(f"{ctx}.topology.kind must be one of {VALID_TOPOLOGIES}, got {kind!r}")
    arch = req_str(topo, "arch", f"{ctx}.topology")
    if arch not in VALID_ARCHES:
        raise ManifestError(f"{ctx}.topology.arch must be one of {VALID_ARCHES}, got {arch!r}")
    hosts_raw = req_dict(topo, "hosts", f"{ctx}.topology")
    hosts: dict[str, dict[str, str]] = {}
    for role in ("sut", "loadgen"):
        h = req_dict(hosts_raw, role, f"{ctx}.topology.hosts")
        hosts[role] = {"machine_type": req_str(h, "machine_type", f"{ctx}.topology.hosts.{role}")}
    if kind == "vm-tier":
        dep_h = req_dict(hosts_raw, "dependency", f"{ctx}.topology.hosts")
        hosts["dependency"] = {
            "machine_type": req_str(dep_h, "machine_type", f"{ctx}.topology.hosts.dependency")
        }
    elif "dependency" in hosts_raw:
        raise ManifestError(f"{ctx}.topology.hosts.dependency is only valid for kind='vm-tier'")
    return {"kind": kind, "arch": arch, "hosts": hosts}


def _parse_sut(raw: dict[str, Any], ctx: str) -> dict[str, Any]:
    sut = req_dict(raw, "sut", ctx)
    execution = req_str(sut, "execution", f"{ctx}.sut")
    if execution not in VALID_EXECUTIONS:
        raise ManifestError(f"{ctx}.sut.execution must be one of {VALID_EXECUTIONS}")
    port = req_int(sut, "port", f"{ctx}.sut", min_val=1)
    if port > 65535:
        raise ManifestError(f"{ctx}.sut.port must be <= 65535, got {port}")
    res = req_dict(sut, "resources", f"{ctx}.sut")
    cpus = req_num(res, "cpus", f"{ctx}.sut.resources", strictly_positive=True)
    mem_mb = req_int(res, "memory_mb", f"{ctx}.sut.resources", min_val=1)
    ready = req_dict(sut, "readiness", f"{ctx}.sut")
    r_path = req_str(ready, "path", f"{ctx}.sut.readiness")
    if not r_path.startswith("/"):
        raise ManifestError(f"{ctx}.sut.readiness.path must start with '/'")
    r_status = req_int(ready, "status", f"{ctx}.sut.readiness", min_val=100)
    if r_status > 599:
        raise ManifestError(f"{ctx}.sut.readiness.status must be 100..599")
    r_timeout = req_num(ready, "timeout_s", f"{ctx}.sut.readiness", strictly_positive=True)
    return {
        "execution": execution,
        "port": port,
        "resources": {"cpus": cpus, "memory_mb": mem_mb},
        "readiness": {"path": r_path, "status": r_status, "timeout_s": r_timeout},
        "env": str_dict(sut.get("env"), f"{ctx}.sut.env"),
    }


def _parse_candidates(raw: dict[str, Any], ctx: str, benchmark_dir: Path) -> tuple[CandidateSpec, ...]:
    cands_raw = raw.get("candidates")
    if not isinstance(cands_raw, list) or len(cands_raw) < 2:
        raise ManifestError(f"{ctx}: 'candidates' must list at least two candidates")
    seen: set[str] = set()
    parsed: list[CandidateSpec] = []
    for idx, entry in enumerate(cands_raw):
        cctx = f"{ctx}.candidates[{idx}]"
        if not isinstance(entry, dict):
            raise ManifestError(f"{cctx} must be a mapping")
        name = validate_name(req_str(entry, "name", cctx), kind="candidate")
        if name in seen:
            raise ManifestError(f"{cctx}: duplicate candidate name {name!r}")
        seen.add(name)
        has_src = entry.get("source") is not None
        has_img = entry.get("image") is not None
        if has_src == has_img:
            raise ManifestError(f"{cctx} ({name}): specify exactly one of 'source' or 'image'")
        source: str | None = None
        image: str | None = None
        if has_src:
            source = req_str(entry, "source", cctx)
            resolve_safe_relpath(benchmark_dir, source, ctx=f"{cctx}.source")
        else:
            image = validate_digest_image(entry.get("image"), f"{cctx}.image")
        color_raw = entry.get("color")
        color = str(color_raw).strip() if isinstance(color_raw, str) and color_raw.strip() else None
        parsed.append(
            CandidateSpec(
                name=name,
                display_name=req_str(entry, "display_name", cctx),
                language=req_str(entry, "language", cctx),
                language_version=req_str(entry, "language_version", cctx),
                framework=req_str(entry, "framework", cctx),
                framework_version=req_str(entry, "framework_version", cctx),
                color=color,
                source=source,
                image=image,
                env=str_dict(entry.get("env"), f"{cctx}.env"),
                tuning=str_dict(entry.get("tuning"), f"{cctx}.tuning"),
            )
        )
    return tuple(parsed)


def _parse_dependencies(raw: dict[str, Any], topo_kind: str, ctx: str) -> tuple[dict[str, Any], ...]:
    deps_raw = raw.get("dependencies", []) or []
    if not isinstance(deps_raw, list):
        raise ManifestError(f"{ctx}.dependencies must be a list")
    if topo_kind != "vm-tier" and deps_raw:
        raise ManifestError(f"{ctx}.dependencies is only allowed when topology.kind == 'vm-tier'")
    out: list[dict[str, Any]] = []
    for idx, dep in enumerate(deps_raw):
        dctx = f"{ctx}.dependencies[{idx}]"
        if not isinstance(dep, dict):
            raise ManifestError(f"{dctx} must be a mapping")
        name = validate_name(req_str(dep, "name", dctx), kind="dependency")
        image = validate_digest_image(dep.get("image"), f"{dctx}.image")
        port = req_int(dep, "port", dctx, min_val=1)
        if port > 65535:
            raise ManifestError(f"{dctx}.port must be <= 65535")
        ready = req_dict(dep, "readiness", dctx)
        if ("tcp" in ready) == ("http" in ready):
            raise ManifestError(f"{dctx}.readiness must specify either 'tcp' or 'http'")
        reset = req_dict(dep, "reset", dctx)
        cmd = reset.get("command")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
            raise ManifestError(f"{dctx}.reset.command must be a non-empty list of strings")
        out.append(
            {
                "name": name,
                "image": image,
                "port": port,
                "env": str_dict(dep.get("env"), f"{dctx}.env"),
                "readiness": ready,
                "reset": {"command": [str(x) for x in cmd]},
            }
        )
    return tuple(out)


def _parse_conformance(raw: dict[str, Any], ctx: str, benchmark_dir: Path) -> tuple[dict[str, Any], ...]:
    items = raw.get("conformance")
    if not isinstance(items, list) or not items:
        raise ManifestError(f"{ctx}: 'conformance' must be a non-empty list")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(items):
        cctx = f"{ctx}.conformance[{idx}]"
        if not isinstance(item, dict):
            raise ManifestError(f"{cctx} must be a mapping")
        name = req_str(item, "name", cctx)
        if name in seen:
            raise ManifestError(f"{cctx}: duplicate conformance check name {name!r}")
        seen.add(name)
        req = parse_request_spec(item.get("request"), cctx, benchmark_dir=benchmark_dir)
        exp_raw = req_dict(item, "expect", cctx)
        status = req_int(exp_raw, "status", f"{cctx}.expect", min_val=100)
        if status > 599:
            raise ManifestError(f"{cctx}.expect.status must be 100..599")
        body_keys = [k for k in ("body", "json", "body_sha256") if exp_raw.get(k) is not None]
        if len(body_keys) != 1:
            raise ManifestError(
                f"{cctx}.expect must specify exactly one of 'body', 'json', or 'body_sha256'"
            )
        expect: dict[str, Any] = {
            "status": status,
            "headers": str_dict(exp_raw.get("headers"), f"{cctx}.expect.headers"),
        }
        bk = body_keys[0]
        if bk == "body":
            if not isinstance(exp_raw["body"], str):
                raise ManifestError(f"{cctx}.expect.body must be a string")
            expect["body"] = exp_raw["body"]
        elif bk == "json":
            expect["json"] = exp_raw["json"]
        else:
            sha = str(exp_raw["body_sha256"]).strip().lower()
            if not SHA256_RE.match(sha):
                raise ManifestError(f"{cctx}.expect.body_sha256 must be 64 hex chars")
            expect["body_sha256"] = sha
        out.append({"name": name, "request": req, "expect": expect})
    return tuple(out)


def _parse_parity(
    raw: dict[str, Any], candidate_names: set[str], ctx: str
) -> tuple[dict[str, Any], ...]:
    rows = raw.get("parity")
    if not isinstance(rows, list):
        raise ManifestError(f"{ctx}: 'parity' must be a list")
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, row in enumerate(rows):
        pctx = f"{ctx}.parity[{idx}]"
        if not isinstance(row, dict):
            raise ManifestError(f"{pctx} must be a mapping")
        pid = req_str(row, "id", pctx)
        if pid in seen_ids:
            raise ManifestError(f"{pctx}: duplicate parity id {pid!r}")
        seen_ids.add(pid)
        aspect = req_str(row, "aspect", pctx)
        has_same = row.get("same") is not None
        has_vals = row.get("values") is not None
        if has_same == has_vals:
            raise ManifestError(f"{pctx} ({pid}): specify exactly one of 'same' or 'values'")
        entry: dict[str, Any] = {"id": pid, "aspect": aspect}
        if has_same:
            entry["same"] = req_str(row, "same", pctx)
        else:
            vals = str_dict(row.get("values"), f"{pctx}.values")
            if set(vals.keys()) != candidate_names:
                raise ManifestError(
                    f"{pctx}.values keys {sorted(vals)} must match candidates {sorted(candidate_names)}"
                )
            entry["values"] = vals
        out.append(entry)
    missing = [pid for pid in REQUIRED_PARITY_IDS if pid not in seen_ids]
    if missing:
        raise ManifestError(f"{ctx}.parity missing required row(s): {', '.join(missing)}")
    return tuple(out)


def load_benchmark_manifest(path: Path) -> BenchmarkManifest:
    """Load and validate a benchmark.yaml manifest."""
    raw = load_yaml_dict(path, "benchmark")
    ctx = str(path)
    slug = validate_name(req_str(raw, "slug", ctx), kind="slug")
    if path.parent.name != slug:
        raise ManifestError(f"{ctx}: slug {slug!r} must match directory name {path.parent.name!r}")
    tags_raw = raw.get("tags", [])
    if not isinstance(tags_raw, list) or not all(isinstance(t, str) and t.strip() for t in tags_raw):
        raise ManifestError(f"{ctx}: 'tags' must be a list of non-empty strings")
    inspired_raw = raw.get("inspired_by")
    inspired_by = str(inspired_raw).strip() if isinstance(inspired_raw, str) and inspired_raw.strip() else None

    topology = _parse_topology(raw, ctx)
    sut = _parse_sut(raw, ctx)
    candidates = _parse_candidates(raw, ctx, path.parent)
    dependencies = _parse_dependencies(raw, topology["kind"], ctx)
    conformance = _parse_conformance(raw, ctx, path.parent)
    parity = _parse_parity(raw, {c.name for c in candidates}, ctx)

    cap = machine_type_capacity(topology["hosts"]["sut"]["machine_type"])
    if cap is not None:
        max_vcpus, max_mem_mb = cap
        if sut["resources"]["cpus"] > max_vcpus or sut["resources"]["memory_mb"] > max_mem_mb:
            raise ManifestError(
                f"{ctx}: sut.resources ({sut['resources']['cpus']} CPUs, {sut['resources']['memory_mb']} MB) "
                f"exceed {topology['hosts']['sut']['machine_type']} ({max_vcpus} CPUs, {max_mem_mb} MB)"
            )

    return BenchmarkManifest(
        slug=slug,
        title=req_str(raw, "title", ctx),
        summary=req_str(raw, "summary", ctx),
        question=req_str(raw, "question", ctx),
        tags=tuple(t.strip() for t in tags_raw),
        inspired_by=inspired_by,
        topology=topology,
        sut=sut,
        candidates=candidates,
        dependencies=dependencies,
        conformance=conformance,
        parity=parity,
        path=path,
    )
