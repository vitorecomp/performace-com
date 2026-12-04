"""Deterministic bundle packaging, safe unpacking, and smoke verification gate."""

from __future__ import annotations

import gzip
import hashlib
import os
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from helpers.common.errors import BenchError
from helpers.common.jsonio import read_json, write_json

_SKIP_DIR_NAMES = frozenset({"__pycache__", ".pytest_cache", "target", ".zig-cache", "zig-out"})
_SKIP_SUFFIXES = (".pyc", ".pyo")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tar_filter(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.mtime = 0
    return info


def _collect_tree_files(root: Path, *, exclude_top_dirs: frozenset[str]) -> list[tuple[Path, str]]:
    if not root.is_dir():
        return []
    items: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        rel_dir = cur.relative_to(root)
        kept: list[str] = []
        for d in sorted(dirnames):
            if d in _SKIP_DIR_NAMES:
                continue
            if rel_dir == Path(".") and d in exclude_top_dirs:
                continue
            kept.append(d)
        dirnames[:] = kept
        for fname in sorted(filenames):
            if fname.endswith(_SKIP_SUFFIXES):
                continue
            full = cur / fname
            rel = full.relative_to(root).as_posix()
            items.append((full, rel))
    items.sort(key=lambda item: item[1])
    return items


def build_bundle(repo_root: Path, slug: str, out_path: Path) -> tuple[Path, str]:
    """Create deterministic bundle.tar.gz: helpers (minus infra) + benchmarks/<slug> (minus results)."""
    helpers_dir = repo_root / "helpers"
    bench_dir = repo_root / "benchmarks" / slug
    if not helpers_dir.is_dir():
        raise BenchError(f"Missing helpers directory: {helpers_dir}")
    if not bench_dir.is_dir():
        raise BenchError(f"Missing benchmark directory: {bench_dir}")

    entries: list[tuple[Path, str]] = []
    for src, rel in _collect_tree_files(helpers_dir, exclude_top_dirs=frozenset({"infra"})):
        entries.append((src, f"helpers/{rel}"))
    for src, rel in _collect_tree_files(bench_dir, exclude_top_dirs=frozenset({"results"})):
        entries.append((src, f"benchmarks/{slug}/{rel}"))
    entries.sort(key=lambda item: item[1])

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="._perfbench_bundle_", dir=str(out_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as raw_fh:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz:
                with tarfile.open(fileobj=gz, mode="w") as tar:
                    for src, arcname in entries:
                        tar.add(src, arcname=arcname, recursive=False, filter=_tar_filter)
            raw_fh.flush()
            os.fsync(raw_fh.fileno())
        os.replace(tmp_path, out_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    return out_path, _sha256_file(out_path)


def unpack_bundle(archive_path: Path, dest_dir: Path) -> Path:
    """Safely extract bundle.tar.gz into dest_dir, rejecting path escapes or symlinks."""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, mode="r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            if member.issym() or member.islnk():
                raise BenchError(f"Refusing unsafe link member in bundle: {member.name!r}")
            target = (dest_root / member.name).resolve()
            if not target.is_relative_to(dest_root):
                raise BenchError(f"Bundle member escapes destination: {member.name!r}")
        extract_kwargs: dict[str, Any] = {"path": dest_root}
        if hasattr(tarfile, "data_filter"):
            extract_kwargs["filter"] = "data"
        for member in members:
            tar.extract(member, **extract_kwargs)
    return dest_root


def _hash_tree(root: Path, *, exclude_top_dirs: frozenset[str]) -> str:
    digest = hashlib.sha256()
    for src, rel in _collect_tree_files(root, exclude_top_dirs=exclude_top_dirs):
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(_sha256_file(src).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def compute_smoke_hashes(repo_root: Path, slug: str) -> tuple[str, str]:
    """Return (benchmark_sha256, helpers_sha256) for smoke record gating."""
    bench_hash = _hash_tree(repo_root / "benchmarks" / slug, exclude_top_dirs=frozenset({"results"}))
    helpers_hash = _hash_tree(repo_root / "helpers", exclude_top_dirs=frozenset({"infra"}))
    return bench_hash, helpers_hash


def smoke_record_path(repo_root: Path, slug: str) -> Path:
    return repo_root / ".bench_work" / "smoke" / f"{slug}.json"


def write_smoke_record(repo_root: Path, slug: str, run_id: str) -> Path:
    """Record a passing local smoke run for slug and current helpers/benchmark content."""
    bench_hash, helpers_hash = compute_smoke_hashes(repo_root, slug)
    record = {
        "schema_version": 1,
        "slug": slug,
        "run_id": run_id,
        "provider": "local",
        "profile": "smoke",
        "passed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "benchmark_sha256": bench_hash,
        "helpers_sha256": helpers_hash,
    }
    path = smoke_record_path(repo_root, slug)
    write_json(path, record, indent=2)
    return path


def verify_smoke_record(repo_root: Path, slug: str) -> dict[str, Any]:
    """Ensure a local smoke run passed for the exact current benchmark and helpers content."""
    path = smoke_record_path(repo_root, slug)
    if not path.is_file():
        raise BenchError(
            f"GCP run blocked: no passing local smoke run recorded for {slug!r} ({path}).",
            hint=f"Run `./bench run {slug} --local` first.",
        )
    rec = read_json(path)
    if not isinstance(rec, dict) or rec.get("slug") != slug:
        raise BenchError(
            f"Invalid smoke record {path}.",
            hint=f"Re-run `./bench run {slug} --local`.",
        )
    bench_hash, helpers_hash = compute_smoke_hashes(repo_root, slug)
    if rec.get("benchmark_sha256") != bench_hash or rec.get("helpers_sha256") != helpers_hash:
        raise BenchError(
            f"GCP run blocked: benchmark or helpers content changed since the last local smoke run for {slug!r}.",
            hint=f"Re-run `./bench run {slug} --local` before running on GCP.",
        )
    return rec
