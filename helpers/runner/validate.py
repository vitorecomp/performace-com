"""Validation checks for benchmarks, manifests, Dockerfiles, specs, and Terraform."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from helpers.common import proc
from helpers.common.errors import BenchError, ManifestError
from helpers.common.jsonio import read_json
from helpers.runner.dockerfile import check_dockerfile_base_images
from helpers.runner.manifest import (
    BenchmarkManifest,
    ScenariosManifest,
    check_conformance_coverage,
    load_benchmark_manifest,
    load_scenarios_manifest,
    resolve_safe_relpath,
)
from helpers.runner.schema_utils import find_latest_pricing, pricing_has_machine

CheckStatus = Literal["PASS", "WARN", "FAIL", "SKIP"]

DEFAULT_SPEC_HEADINGS: tuple[str, ...] = (
    "Question",
    "Candidates",
    "Workload",
    "Fairness",
    "Environment",
    "Metrics and verdict",
    "How it was built",
    "Verification status",
    "Known limits",
    "Runs",
)

_H2_RE = re.compile(r"^##\s+(.+?)\s*$")


@dataclass(frozen=True)
class CheckResult:
    """One named validation check outcome."""

    check_id: str
    status: CheckStatus
    file: str
    message: str
    hint: str | None = None


def _rel(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return str(path)


def _expected_spec_headings(repo_root: Path) -> tuple[str, ...]:
    template = repo_root / "specs" / "TEMPLATE.md"
    if not template.is_file():
        return DEFAULT_SPEC_HEADINGS
    found = [
        m.group(1).strip()
        for line in template.read_text(encoding="utf-8", errors="replace").splitlines()
        if (m := _H2_RE.match(line))
    ]
    return tuple(found) if found else DEFAULT_SPEC_HEADINGS


def _check_sources_and_images(
    bm: BenchmarkManifest, bench_dir: Path, rel_bench: str
) -> list[CheckResult]:
    is_native = bm.sut["execution"] == "native"
    src_errs: list[str] = []
    base_errs: list[str] = []
    for cand in bm.candidates:
        if cand.source is None:
            continue
        src_dir = resolve_safe_relpath(bench_dir, cand.source, ctx=cand.name)
        if not src_dir.is_dir():
            src_errs.append(f"{cand.name}: missing directory {cand.source}")
            continue
        if is_native:
            for s in ("build.sh", "run.sh"):
                if not (src_dir / s).is_file():
                    src_errs.append(f"{cand.name}: missing {cand.source}/{s}")
        else:
            df = src_dir / "Dockerfile"
            if not df.is_file():
                src_errs.append(f"{cand.name}: missing {cand.source}/Dockerfile")
            else:
                base_errs.extend(f"{cand.source}/Dockerfile {e}" for e in check_dockerfile_base_images(df))

    out = [
        CheckResult(
            "manifest.candidates.sources",
            "FAIL" if src_errs else "PASS",
            rel_bench,
            "; ".join(src_errs) if src_errs else "All candidate sources/images present",
            hint="Ensure every source candidate directory and build files exist." if src_errs else None,
        )
    ]
    if not is_native:
        out.append(
            CheckResult(
                "manifest.candidates.base_images",
                "FAIL" if base_errs else "PASS",
                rel_bench,
                "; ".join(base_errs) if base_errs else "All Dockerfile base images are pinned",
                hint="Pin every Dockerfile FROM to a tag or @sha256 digest (never :latest)." if base_errs else None,
            )
        )
    return out


def _check_spec_and_readme(repo_root: Path, slug: str, bench_dir: Path) -> list[CheckResult]:
    out: list[CheckResult] = []
    spec_path = repo_root / "specs" / f"{slug}.md"
    rel_spec = _rel(spec_path, repo_root)
    expected = _expected_spec_headings(repo_root)
    if not spec_path.is_file():
        out.append(
            CheckResult(
                "spec.exists_and_headings",
                "FAIL",
                rel_spec,
                f"Missing benchmark spec {rel_spec}",
                hint="Create the spec from specs/TEMPLATE.md (or `./bench new <slug>`).",
            )
        )
    else:
        found = [
            m.group(1).strip()
            for line in spec_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if (m := _H2_RE.match(line))
        ]
        pos = 0
        missing: list[str] = []
        for req in expected:
            try:
                pos = found.index(req, pos) + 1
            except ValueError:
                missing.append(req)
        out.append(
            CheckResult(
                "spec.exists_and_headings",
                "FAIL" if missing else "PASS",
                rel_spec,
                f"Missing or out-of-order spec section(s): {', '.join(missing)}"
                if missing
                else f"Spec contains all {len(expected)} required headings in order",
                hint="Include all 10 ## headings from specs/TEMPLATE.md in exact order." if missing else None,
            )
        )

    readme_path = bench_dir / "README.md"
    rel_readme = _rel(readme_path, repo_root)
    if not readme_path.is_file():
        out.append(
            CheckResult(
                "readme.exists_and_block",
                "FAIL",
                rel_readme,
                f"Missing benchmark README {rel_readme}",
                hint="Create README.md with <!-- perfbench:begin results --> and <!-- perfbench:end results -->.",
            )
        )
    else:
        txt = readme_path.read_text(encoding="utf-8", errors="replace")
        b_m, e_m = "<!-- perfbench:begin results -->", "<!-- perfbench:end results -->"
        ok = 0 <= txt.find(b_m) < txt.find(e_m)
        out.append(
            CheckResult(
                "readme.exists_and_block",
                "PASS" if ok else "FAIL",
                rel_readme,
                "Benchmark README has valid `results` marker block" if ok else "Missing valid `results` marker block",
                hint=None if ok else f"Add {b_m} ... {e_m} to {rel_readme}.",
            )
        )
    return out


def _validate_terraform_topology(
    repo_root: Path, kind: str, results: list[CheckResult], seen: set[str]
) -> None:
    if kind in seen:
        return
    seen.add(kind)
    infra_root = repo_root / "helpers" / "infra"
    tf_dir = infra_root / kind
    rel_tf = _rel(tf_dir, repo_root)
    if not tf_dir.is_dir():
        results.append(CheckResult("terraform.validate", "SKIP", rel_tf, f"Terraform directory for {kind!r} not present yet"))
        return
    tf_bin = shutil.which("terraform")
    if tf_bin is None:
        results.append(CheckResult("terraform.validate", "SKIP", rel_tf, "terraform binary not found; skipped"))
        return

    with tempfile.TemporaryDirectory(prefix="perfbench-tfval-") as tmp:
        tmp_infra = Path(tmp) / "infra"
        shutil.copytree(infra_root, tmp_infra, ignore=shutil.ignore_patterns(".terraform"))
        tmp_target = tmp_infra / kind
        env = {"TF_PLUGIN_CACHE_DIR": os.environ["TF_PLUGIN_CACHE_DIR"]} if "TF_PLUGIN_CACHE_DIR" in os.environ else None
        try:
            proc.run([tf_bin, f"-chdir={tmp_target}", "init", "-backend=false", "-input=false"], timeout_s=120.0, env=env)
            proc.run([tf_bin, f"-chdir={tmp_target}", "validate", "-no-color"], timeout_s=60.0, env=env)
        except BenchError as exc:
            results.append(
                CheckResult(
                    "terraform.validate",
                    "FAIL",
                    rel_tf,
                    exc.message,
                    hint="Run `terraform fmt` and `terraform validate` in the topology directory.",
                )
            )
            return
    results.append(CheckResult("terraform.validate", "PASS", rel_tf, f"Terraform config for {kind} is valid"))


def validate_benchmark(
    repo_root: Path,
    slug: str,
    *,
    run_terraform: bool = True,
    validated_tf_kinds: set[str] | None = None,
) -> list[CheckResult]:
    """Run all section 15 validation checks for a single benchmark slug."""
    results: list[CheckResult] = []
    bench_dir = repo_root / "benchmarks" / slug
    bench_yaml = bench_dir / "benchmark.yaml"
    scen_yaml = bench_dir / "workload" / "scenarios.yaml"
    rel_bench, rel_scen = _rel(bench_yaml, repo_root), _rel(scen_yaml, repo_root)

    bm: BenchmarkManifest | None = None
    try:
        bm = load_benchmark_manifest(bench_yaml)
        results.append(CheckResult("manifest.benchmark.parse", "PASS", rel_bench, f"benchmark.yaml valid ({len(bm.candidates)} candidates)"))
        results.append(CheckResult("manifest.parity.complete", "PASS", rel_bench, "All required parity rows present"))
    except ManifestError as exc:
        results.append(CheckResult("manifest.benchmark.parse", "FAIL", rel_bench, exc.message, hint=exc.hint or "Fix benchmark.yaml."))

    sm: ScenariosManifest | None = None
    try:
        sm = load_scenarios_manifest(scen_yaml, benchmark_dir=bench_dir)
        results.append(CheckResult("manifest.scenarios.parse", "PASS", rel_scen, f"scenarios.yaml valid ({len(sm.scenarios)} scenarios, smoke < 30s)"))
    except ManifestError as exc:
        results.append(CheckResult("manifest.scenarios.parse", "FAIL", rel_scen, exc.message, hint=exc.hint or "Fix workload/scenarios.yaml."))

    if bm is not None and sm is not None:
        uncovered = check_conformance_coverage(bm, sm)
        results.append(
            CheckResult(
                "manifest.conformance.coverage",
                "FAIL" if uncovered else "PASS",
                rel_bench,
                f"Scenario request(s) missing conformance check: {', '.join(uncovered)}" if uncovered else "Every scenario request is covered by conformance",
                hint="Add a conformance entry covering each scenario's method and path." if uncovered else None,
            )
        )

    if bm is not None:
        results.extend(_check_sources_and_images(bm, bench_dir, rel_bench))
        pricing_path = find_latest_pricing(repo_root)
        if pricing_path is None:
            results.append(CheckResult("pricing.machine_types", "WARN", rel_bench, "No pricing snapshot found under helpers/infra/pricing/gcp-*.json", hint="Run `./bench pricing update`."))
        else:
            pdata = read_json(pricing_path)
            missing_mt = [f"{r}={h['machine_type']}" for r, h in bm.topology["hosts"].items() if not pricing_has_machine(pdata, h["machine_type"])]
            results.append(
                CheckResult(
                    "pricing.machine_types",
                    "WARN" if missing_mt else "PASS",
                    _rel(pricing_path, repo_root),
                    f"Machine type(s) missing from pricing snapshot: {', '.join(missing_mt)}" if missing_mt else "All topology machine types found in pricing snapshot",
                    hint="Run `./bench pricing update` or verify machine type names." if missing_mt else None,
                )
            )

    results.extend(_check_spec_and_readme(repo_root, slug, bench_dir))

    if bm is not None:
        if run_terraform:
            _validate_terraform_topology(repo_root, bm.topology["kind"], results, validated_tf_kinds if validated_tf_kinds is not None else set())
        else:
            results.append(CheckResult("terraform.validate", "SKIP", f"helpers/infra/{bm.topology['kind']}", "Skipped (--no-terraform)"))
    return results


def discover_benchmarks(repo_root: Path) -> list[str]:
    """Return sorted benchmark directory slugs under benchmarks/."""
    broot = repo_root / "benchmarks"
    if not broot.is_dir():
        return []
    return sorted(p.name for p in broot.iterdir() if p.is_dir() and not p.name.startswith("."))


def run_validate(
    repo_root: Path,
    *,
    slug: str | None = None,
    validate_all: bool = False,
    no_terraform: bool = False,
) -> tuple[list[CheckResult], bool]:
    """Validate one benchmark or all benchmarks; return (results, passed)."""
    if slug is not None and not validate_all:
        if not (repo_root / "benchmarks" / slug).is_dir():
            return (
                [CheckResult("manifest.benchmark.parse", "FAIL", f"benchmarks/{slug}/benchmark.yaml", f"Benchmark directory does not exist: benchmarks/{slug}", hint="Check slug or run `./bench new <slug>`.")],
                False,
            )
        slugs = [slug]
    else:
        slugs = discover_benchmarks(repo_root)

    if not slugs:
        return ([CheckResult("validate.discovery", "PASS", "benchmarks/", "No benchmarks present yet under benchmarks/")], True)

    all_results: list[CheckResult] = []
    tf_seen: set[str] = set()
    for item in slugs:
        all_results.extend(validate_benchmark(repo_root, item, run_terraform=not no_terraform, validated_tf_kinds=tf_seen))
    return all_results, not any(r.status == "FAIL" for r in all_results)
