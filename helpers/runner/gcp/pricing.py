"""Capture and load dated GCP Compute Engine pricing snapshots.

Fetches public Google Cloud pricing pages (zero cloud credentials) and stores
compute-only hourly USD rates (on-demand and Spot) in
``helpers/infra/pricing/gcp-<YYYY-MM-DD>.json``.
"""

from __future__ import annotations

import html as html_lib
import json
import re
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PRICING_BASIS = "compute list price, disks and network not included"
DEFAULT_PRICING_REL_DIR = Path("helpers/infra/pricing")
DEFAULT_REGIONS: tuple[str, ...] = ("us-central1",)
REQUIRED_MACHINE_TYPES: tuple[str, ...] = (
    "c4-standard-4",
    "c4-standard-16",
)
DEFAULT_MACHINE_TYPES: tuple[str, ...] = (
    "c4-standard-4",
    "c4-standard-8",
    "c4-standard-16",
    "c4-standard-32",
    "c4a-standard-4",
    "c4a-standard-16",
    "n4-standard-4",
    "n4-standard-16",
    "n2-standard-4",
    "n2-standard-8",
    "n2-standard-16",
    "e2-standard-4",
    "e2-standard-8",
    "e2-standard-16",
)

PUBLIC_PRICING_URLS: dict[str, str] = {
    "general_purpose": "https://cloud.google.com/products/compute/pricing/general-purpose",
    "spot": "https://cloud.google.com/spot-vms/pricing",
}

_SNAPSHOT_NAME_RE = re.compile(r"^gcp-(\d{4}-\d{2}-\d{2})\.json$")
_PRICE_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:/\s*1\s*hour)")
_AF_BLOCK_RE = re.compile(
    r"AF_initDataCallback\(\{key:\s*'[^']+',\s*hash:\s*'[^']+',\s*data:(.*?), sideChannel:",
    re.S,
)


@dataclass(frozen=True)
class PricingSnapshot:
    """Loaded GCP pricing snapshot (contract 14.4)."""

    path: Path
    effective_date: str
    captured_at: str
    currency: str
    basis: str
    sources: tuple[str, ...]
    regions: dict[str, dict[str, dict[str, float | None]]]

    def machine_rates(self, region: str, machine_type: str) -> dict[str, float | None] | None:
        """Return {'on_demand': ..., 'spot': ...} or None if absent."""
        reg = self.regions.get(region)
        if not isinstance(reg, dict):
            return None
        entry = reg.get(machine_type)
        if not isinstance(entry, dict):
            return None
        return {
            "on_demand": _as_opt_float(entry.get("on_demand")),
            "spot": _as_opt_float(entry.get("spot")),
        }

    def hourly_rate(
        self,
        region: str,
        machine_type: str,
        provisioning: str = "spot",
    ) -> float | None:
        """Return hourly USD list price for machine_type in region, or None."""
        rates = self.machine_rates(region, machine_type)
        if rates is None:
            return None
        tier = "spot" if provisioning.lower() == "spot" else "on_demand"
        return rates.get(tier)

    def has_machine_type(self, region: str, machine_type: str) -> bool:
        """Return True if machine_type has at least an on-demand rate in region."""
        rates = self.machine_rates(region, machine_type)
        return rates is not None and rates.get("on_demand") is not None


def _as_opt_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    return None


def find_latest_snapshot(
    pricing_dir: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> Path | None:
    """Return the newest ``gcp-YYYY-MM-DD.json`` file in pricing_dir, or None."""
    base = pricing_dir
    if base is None:
        base = (repo_root or Path.cwd()) / DEFAULT_PRICING_REL_DIR
    if not base.is_dir():
        return None
    dated: list[tuple[str, Path]] = []
    for entry in base.iterdir():
        if not entry.is_file():
            continue
        match = _SNAPSHOT_NAME_RE.match(entry.name)
        if match:
            dated.append((match.group(1), entry))
    if not dated:
        return None
    dated.sort(key=lambda item: item[0])
    return dated[-1][1]


def load_pricing_snapshot(
    path: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> PricingSnapshot | None:
    """Load a pricing snapshot JSON file (defaulting to the newest snapshot)."""
    target = path if path is not None else find_latest_snapshot(repo_root=repo_root)
    if target is None or not target.is_file():
        return None
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Pricing snapshot {target} must contain a JSON object.")
    regions_raw = raw.get("regions")
    regions: dict[str, dict[str, dict[str, float | None]]] = {}
    if isinstance(regions_raw, dict):
        for reg_name, machines in regions_raw.items():
            if not isinstance(machines, dict):
                continue
            reg_map: dict[str, dict[str, float | None]] = {}
            for mt, tiers in machines.items():
                if not isinstance(tiers, dict):
                    continue
                reg_map[str(mt)] = {
                    "on_demand": _as_opt_float(tiers.get("on_demand")),
                    "spot": _as_opt_float(tiers.get("spot")),
                }
            regions[str(reg_name)] = reg_map
    return PricingSnapshot(
        path=target,
        effective_date=str(raw.get("effective_date") or ""),
        captured_at=str(raw.get("captured_at") or ""),
        currency=str(raw.get("currency") or "USD"),
        basis=str(raw.get("basis") or PRICING_BASIS),
        sources=tuple(str(u) for u in (raw.get("sources") or ())),
        regions=regions,
    )


def estimate_run_cost(
    snapshot: PricingSnapshot | None,
    *,
    region: str,
    machine_types: Mapping[str, str] | Sequence[str],
    duration_s: float,
    provisioning: str = "spot",
) -> tuple[float | None, list[str]]:
    """Estimate compute cost in USD for the given machines and duration.

    Per contract 14.4: if the snapshot or any machine type is missing, returns
    ``(None, warnings)`` and never guesses a price.
    """
    warnings: list[str] = []
    if snapshot is None:
        warnings.append("No GCP pricing snapshot found; run `./bench pricing update`.")
        return None, warnings

    if isinstance(machine_types, Mapping):
        mt_list = [str(v) for v in machine_types.values()]
    else:
        mt_list = [str(v) for v in machine_types]

    hours = max(0.0, float(duration_s)) / 3600.0
    total_per_hour = 0.0
    missing = False
    for mt in mt_list:
        rate = snapshot.hourly_rate(region, mt, provisioning)
        if rate is None:
            warnings.append(
                f"No {provisioning} price for {mt} in {region} "
                f"(snapshot {snapshot.effective_date or snapshot.path.name})."
            )
            missing = True
        else:
            total_per_hour += rate

    if missing:
        return None, warnings
    return round(total_per_hour * hours, 6), warnings


def _extract_cell_text(cell: Any) -> str:
    parts: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, str):
            text = re.sub(r"<[^>]+>", " ", node)
            text = re.sub(r"\s+", " ", html_lib.unescape(text)).strip()
            if text and not text.startswith("http"):
                parts.append(text)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(cell)
    return " ".join(parts)


def _parse_hourly_usd(text: str) -> float | None:
    if not text or "N/A" in text or "month" in text.lower():
        return None
    normalized = re.sub(r"\$\s*([0-9]+)\s*\.", r"$\1.", text)
    match = _PRICE_RE.search(normalized)
    if not match:
        return None
    return float(match.group(1).replace(",", ""))


def extract_region_tables(
    raw_html: str,
    regions: set[str],
) -> list[tuple[str, list[str], list[list[str]]]]:
    """Extract embedded pricing tables for requested regions from a GCP pricing page."""
    matches = list(_AF_BLOCK_RE.finditer(raw_html))
    if not matches:
        raise ValueError("Could not locate embedded AF_initDataCallback pricing JSON.")

    tables: list[tuple[str, list[str], list[list[str]]]] = []
    for match in matches:
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue

        def walk(node: Any) -> None:
            if isinstance(node, list):
                if len(node) >= 3 and isinstance(node[2], str):
                    matched_reg = next((r for r in regions if f"({r})" in node[2]), None)
                    if matched_reg and isinstance(node[0], list) and isinstance(node[1], list):
                        thead, tbody = node[0], node[1]
                        hrow = (
                            thead[0][0]
                            if (thead and isinstance(thead[0], list) and thead[0])
                            else []
                        )
                        hdrs = (
                            [_extract_cell_text(c) for c in hrow] if isinstance(hrow, list) else []
                        )
                        rows: list[list[str]] = []
                        for rwrap in tbody:
                            if not isinstance(rwrap, list) or not rwrap:
                                continue
                            row = rwrap[0] if isinstance(rwrap[0], list) else rwrap
                            rows.append([_extract_cell_text(c) for c in row])
                        tables.append((matched_reg, hdrs, rows))
                for item in node:
                    walk(item)
            elif isinstance(node, dict):
                for val in node.values():
                    walk(val)

        walk(payload)
    return tables


def parse_compute_prices(
    raw_pages: Mapping[str, str],
    regions: set[str],
    machine_types: set[str],
) -> dict[str, dict[str, dict[str, float | None]]]:
    """Parse on-demand and Spot hourly USD compute prices from raw HTML pages."""
    result: dict[str, dict[str, dict[str, float | None]]] = {r: {} for r in regions}
    col_map: dict[str, tuple[str, ...]] = {
        "on_demand": ("Price (USD)", "On-demand price", "Default * (USD)", "Default* (USD)"),
        "spot": ("Current Spot pricing", "Spot price"),
    }

    for raw_html in raw_pages.values():
        for reg, headers, rows in extract_region_tables(raw_html, regions):
            for row in rows:
                if not row or row[0] not in machine_types:
                    continue
                entry = result[reg].setdefault(row[0], {"on_demand": None, "spot": None})
                for header, val in zip(headers, row):
                    price = _parse_hourly_usd(val)
                    if price is None:
                        continue
                    for tier, prefixes in col_map.items():
                        if any(header.startswith(p) for p in prefixes):
                            if entry[tier] is None:
                                entry[tier] = round(price, 6)
    return result


def _fetch_html(name: str, url: str, html_dir: Path | None) -> str:
    if html_dir is not None:
        for ext in (".html", ".raw"):
            cand = html_dir / f"{name}{ext}"
            if cand.is_file():
                return cand.read_text(encoding="utf-8")
        raise FileNotFoundError(f"Cached pricing HTML for {name!r} not found in {html_dir}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def discover_benchmark_machine_types(repo_root: Path) -> set[str]:
    """Scan benchmarks/*/benchmark.yaml for declared machine types."""
    found: set[str] = set()
    bdir = repo_root / "benchmarks"
    if not bdir.is_dir():
        return found
    mt_re = re.compile(r"machine_type\s*:\s*['\"]?([a-z0-9-]+)['\"]?")
    for manifest in sorted(bdir.glob("*/benchmark.yaml")):
        try:
            text = manifest.read_text(encoding="utf-8")
        except OSError:
            continue
        for match in mt_re.finditer(text):
            found.add(match.group(1))
    return found


def update_pricing_snapshot(
    *,
    repo_root: Path,
    regions: Sequence[str] = DEFAULT_REGIONS,
    machine_types: Sequence[str] | None = None,
    html_dir: Path | None = None,
    effective_date: str | None = None,
    captured_at: str | None = None,
    output_path: Path | None = None,
) -> Path:
    """Capture public GCP pricing and write ``helpers/infra/pricing/gcp-<date>.json``."""
    now = datetime.now(timezone.utc)
    eff_date = effective_date or now.strftime("%Y-%m-%d")
    cap_ts = captured_at or now.strftime("%Y-%m-%dT%H:%M:%SZ")

    region_list = sorted({r.strip() for r in regions if r.strip()})
    if not region_list:
        raise ValueError("At least one region is required for pricing capture.")

    requested_types = set(DEFAULT_MACHINE_TYPES) | discover_benchmark_machine_types(repo_root)
    if machine_types is not None:
        requested_types = {mt.strip() for mt in machine_types if mt.strip()}

    raw_pages = {
        key: _fetch_html(key, url, html_dir) for key, url in PUBLIC_PRICING_URLS.items()
    }
    parsed = parse_compute_prices(raw_pages, set(region_list), requested_types)

    regions_out: dict[str, dict[str, dict[str, float | None]]] = {}
    for reg in region_list:
        reg_entries: dict[str, dict[str, float | None]] = {}
        for mt in sorted(parsed.get(reg, {})):
            tiers = parsed[reg][mt]
            if tiers.get("on_demand") is None and tiers.get("spot") is None:
                continue
            reg_entries[mt] = {
                "on_demand": tiers.get("on_demand"),
                "spot": tiers.get("spot"),
            }
        regions_out[reg] = reg_entries

    if "us-central1" in regions_out and machine_types is None:
        for req_mt in REQUIRED_MACHINE_TYPES:
            entry = regions_out["us-central1"].get(req_mt)
            if not entry or entry.get("on_demand") is None or entry.get("spot") is None:
                raise RuntimeError(
                    f"Failed to capture both on-demand and Spot prices for {req_mt} in us-central1."
                )

    doc: dict[str, Any] = {
        "schema_version": 1,
        "provider": "gcp",
        "effective_date": eff_date,
        "captured_at": cap_ts,
        "currency": "USD",
        "basis": PRICING_BASIS,
        "sources": [PUBLIC_PRICING_URLS[k] for k in sorted(PUBLIC_PRICING_URLS)],
        "regions": regions_out,
    }

    target = output_path or (repo_root / DEFAULT_PRICING_REL_DIR / f"gcp-{eff_date}.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return target
