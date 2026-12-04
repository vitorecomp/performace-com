"""Shared YAML parsing, path safety, digest, and machine-capacity helpers."""

from __future__ import annotations

import base64
import importlib
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

from helpers.common.bus import Bus, gcloud_token_provider, open_bus
from helpers.common.errors import BenchError, ManifestError

SCHEMA_VERSION = 1
DIGEST_RE = re.compile(r"^.+@sha256:[0-9a-f]{64}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_MACHINE_TYPE_RE = re.compile(r"^([a-z0-9]+)-(standard|highmem|highcpu)-(\d+)$")
_FAMILY_MEM_GB_PER_VCPU: dict[tuple[str, str], float] = {
    ("c4", "standard"): 3.75,
    ("c4", "highmem"): 7.75,
    ("c4", "highcpu"): 2.0,
    ("c4a", "standard"): 4.0,
    ("c4a", "highmem"): 8.0,
    ("c4a", "highcpu"): 2.0,
    ("c3", "standard"): 4.0,
    ("c3", "highmem"): 8.0,
    ("c3", "highcpu"): 2.0,
    ("c3d", "standard"): 4.0,
    ("c3d", "highmem"): 8.0,
    ("c3d", "highcpu"): 2.0,
    ("n2", "standard"): 4.0,
    ("n2", "highmem"): 8.0,
    ("n2", "highcpu"): 1.0,
    ("n2d", "standard"): 4.0,
    ("n2d", "highmem"): 8.0,
    ("n2d", "highcpu"): 1.0,
    ("n4", "standard"): 4.0,
    ("n4", "highmem"): 8.0,
    ("n4", "highcpu"): 2.0,
    ("e2", "standard"): 4.0,
    ("e2", "highmem"): 8.0,
    ("e2", "highcpu"): 1.0,
    ("c2", "standard"): 4.0,
    ("t2d", "standard"): 4.0,
    ("t2a", "standard"): 4.0,
}


def machine_type_capacity(machine_type: str) -> tuple[int, int] | None:
    """Return (vcpus, memory_mb) for known GCP machine types, else None."""
    match = _MACHINE_TYPE_RE.match(machine_type.strip())
    if not match:
        return None
    family, tier, raw_vcpus = match.groups()
    gb_per_vcpu = _FAMILY_MEM_GB_PER_VCPU.get((family, tier))
    if gb_per_vcpu is None:
        return None
    vcpus = int(raw_vcpus)
    return vcpus, int(vcpus * gb_per_vcpu * 1024)


def load_yaml_dict(path: Path, label: str) -> dict[str, Any]:
    """Load a YAML file and verify it is a mapping with schema_version=1."""
    if not path.is_file():
        raise ManifestError(
            f"Missing {label} manifest: {path}",
            hint=f"Create {path} following specs/PLATFORM.md section 3.",
        )
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ManifestError(f"Failed to parse {label} manifest {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ManifestError(f"{label} manifest {path} must be a YAML mapping")
    sv = raw.get("schema_version")
    if isinstance(sv, bool) or sv != SCHEMA_VERSION:
        raise ManifestError(f"{path}: schema_version must be {SCHEMA_VERSION}, got {sv!r}")
    return raw


def req_str(mapping: Mapping[str, Any], key: str, ctx: str) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ManifestError(f"{ctx}: {key!r} must be a non-empty string")
    return val.strip()


def req_dict(mapping: Mapping[str, Any], key: str, ctx: str) -> dict[str, Any]:
    val = mapping.get(key)
    if not isinstance(val, dict):
        raise ManifestError(f"{ctx}: {key!r} must be a mapping")
    return dict(val)


def req_int(mapping: Mapping[str, Any], key: str, ctx: str, *, min_val: int = 0) -> int:
    val = mapping.get(key)
    if isinstance(val, bool) or not isinstance(val, int) or val < min_val:
        raise ManifestError(f"{ctx}: {key!r} must be an integer >= {min_val}, got {val!r}")
    return val


def req_num(
    mapping: Mapping[str, Any],
    key: str,
    ctx: str,
    *,
    min_val: float = 0.0,
    strictly_positive: bool = False,
) -> float:
    val = mapping.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ManifestError(f"{ctx}: {key!r} must be a number, got {val!r}")
    num = float(val)
    if strictly_positive and num <= 0:
        raise ManifestError(f"{ctx}: {key!r} must be > 0, got {val!r}")
    if not strictly_positive and num < min_val:
        raise ManifestError(f"{ctx}: {key!r} must be >= {min_val}, got {val!r}")
    return num


def str_dict(raw: Any, ctx: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ManifestError(f"{ctx} must be a mapping")
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k:
            raise ManifestError(f"{ctx} keys must be non-empty strings")
        if isinstance(v, (dict, list)) or v is None:
            raise ManifestError(f"{ctx}[{k!r}] must be a scalar value")
        out[k] = str(v)
    return out


def resolve_safe_relpath(base_dir: Path, rel: str, *, ctx: str) -> Path:
    """Resolve a relative path inside base_dir, rejecting absolute or escaping paths."""
    if not isinstance(rel, str) or not rel.strip() or rel.startswith(("/", "\\")):
        raise ManifestError(f"{ctx}: path {rel!r} must be relative to {base_dir}")
    root = base_dir.resolve()
    target = (root / rel).resolve()
    if not target.is_relative_to(root):
        raise ManifestError(f"{ctx}: path {rel!r} escapes {base_dir}")
    return target


def validate_digest_image(image: Any, ctx: str) -> str:
    """Validate that image contains an immutable @sha256 digest pin."""
    if not isinstance(image, str) or not DIGEST_RE.match(image.strip()):
        raise ManifestError(
            f"{ctx}: image {image!r} must be pinned by @sha256:<64 hex chars>",
            hint="Use an immutable image digest reference such as repo/img:tag@sha256:...",
        )
    return image.strip()


def parse_request_spec(raw: Any, ctx: str, *, benchmark_dir: Path | None) -> dict[str, Any]:
    """Parse an HTTP request spec and encode body/body_file as base64."""
    if not isinstance(raw, dict):
        raise ManifestError(f"{ctx}.request must be a mapping")
    method = req_str(raw, "method", f"{ctx}.request").upper()
    path = req_str(raw, "path", f"{ctx}.request")
    if not path.startswith("/"):
        raise ManifestError(f"{ctx}.request.path must start with '/', got {path!r}")
    headers = str_dict(raw.get("headers"), f"{ctx}.request.headers")
    has_body = raw.get("body") is not None
    has_file = raw.get("body_file") is not None
    if has_body and has_file:
        raise ManifestError(f"{ctx}.request cannot specify both 'body' and 'body_file'")
    body_b64: str | None = None
    if has_body:
        body = raw["body"]
        if not isinstance(body, str):
            raise ManifestError(f"{ctx}.request.body must be a string")
        body_b64 = base64.b64encode(body.encode("utf-8")).decode("ascii")
    elif has_file:
        rel_file = req_str(raw, "body_file", f"{ctx}.request")
        if benchmark_dir is not None:
            target = resolve_safe_relpath(benchmark_dir, rel_file, ctx=f"{ctx}.request.body_file")
            if not target.is_file():
                raise ManifestError(f"{ctx}.request.body_file not found: {target}")
            body_b64 = base64.b64encode(target.read_bytes()).decode("ascii")
    return {
        "method": method,
        "path": path,
        "headers": headers,
        "body_b64": body_b64,
        "body_file": raw.get("body_file"),
    }


def find_latest_pricing(repo_root: Path) -> Path | None:
    """Return the newest helpers/infra/pricing/gcp-*.json file, or None."""
    pricing_dir = repo_root / "helpers" / "infra" / "pricing"
    if not pricing_dir.is_dir():
        return None
    files = sorted(p for p in pricing_dir.glob("gcp-*.json") if p.is_file())
    return files[-1] if files else None


def _extract_tier_price(entry: Any, tier_key: str) -> float | None:
    if not isinstance(entry, dict):
        return None
    for container in (entry.get("hourly_usd"), entry):
        if isinstance(container, dict) and container.get(tier_key) is not None:
            val = container[tier_key]
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
    return None


def _iter_pricing_entries(payload: Any, machine_type: str, region: str) -> list[Any]:
    if not isinstance(payload, dict):
        return []
    matches: list[Any] = []
    for key in ("machines", "machine_types", "prices"):
        sub = payload.get(key)
        if isinstance(sub, dict):
            if machine_type in sub:
                matches.append(sub[machine_type])
            reg_sub = sub.get(region)
            if isinstance(reg_sub, dict) and machine_type in reg_sub:
                matches.append(reg_sub[machine_type])
    regions = payload.get("regions")
    if isinstance(regions, dict) and isinstance(regions.get(region), dict):
        reg_entry = regions[region]
        if machine_type in reg_entry:
            matches.append(reg_entry[machine_type])
        for item in reg_entry.values():
            if isinstance(item, dict) and item.get("machine_type") == machine_type:
                matches.append(item)
    if machine_type in payload:
        matches.append(payload[machine_type])
    return matches


def lookup_hourly_price(
    pricing_data: Any, machine_type: str, provisioning: str, region: str = "us-central1"
) -> float | None:
    """Look up hourly USD price for (machine_type, provisioning, region), else None."""
    tier_key = "spot" if provisioning == "spot" else "on_demand"
    for entry in _iter_pricing_entries(pricing_data, machine_type, region):
        val = _extract_tier_price(entry, tier_key)
        if val is not None:
            return val
    return None


def pricing_has_machine(payload: Any, machine_type: str, region: str = "us-central1") -> bool:
    """Return True if machine_type is present in the pricing snapshot."""
    return bool(_iter_pricing_entries(payload, machine_type, region))


def open_runner_bus(
    url: str, *, token_provider: Callable[[], str] | None = None
) -> Bus:
    """Open a bus for runner-side operations, using gcloud tokens for gs:// URLs."""
    provider = token_provider
    if provider is None and url.startswith("gs://"):
        provider = gcloud_token_provider()
    return open_bus(url, token_provider=provider)


def import_feature_module(
    module_name: str,
    feature: str,
    *,
    missing_self_hint: str | None = None,
) -> Any:
    """Import module_name or raise BenchError naming the actual module that failed."""
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        failed_name = getattr(exc, "name", None) or module_name
        if failed_name != module_name:
            msg = (
                f"Failed to import {module_name!r} for `{feature}`: "
                f"module {failed_name!r} failed to import ({exc})."
            )
            hint = f"Install or fix module {failed_name!r} (or run in the project virtualenv)."
        else:
            msg = f"Module {failed_name!r} is required for `{feature}` ({exc})."
            hint = missing_self_hint or f"Ensure module {failed_name!r} is available on PYTHONPATH."
        raise BenchError(msg, hint=hint) from exc

