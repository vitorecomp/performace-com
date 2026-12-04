"""Environment and .env configuration with precedence: flag > env > .env."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from helpers.common.errors import ConfigError

ENV_FILENAME = ".env"
ENV_FILE_VAR = "PERFBENCH_ENV_FILE"
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_REGION_RE = re.compile(r"^[a-z]+-[a-z]+[0-9]+$")
_ZONE_RE = re.compile(r"^[a-z]+-[a-z]+[0-9]+-[a-z]+$")
_INLINE_COMMENT_RE = re.compile(r"\s+#.*$")
_DOUBLE_QUOTE_ESCAPE_RE = re.compile(r'\\(["\\nt])')
_DOUBLE_QUOTE_ESCAPES = {'"': '"', "\\": "\\", "n": "\n", "t": "\t"}


@dataclass(frozen=True)
class RunSettings:
    """Resolved cloud/run configuration settings."""

    project: str | None
    region: str
    zones: tuple[str, ...]
    budget_usd: float
    provisioning: str


_QUOTED_DOUBLE_RE = re.compile(r'^"((?:[^"\\]|\\.)*)"(?:\s+#.*)?\s*$')
_QUOTED_SINGLE_RE = re.compile(r"^'([^']*)'(?:\s+#.*)?\s*$")


def _parse_dotenv_value(raw: str) -> str:
    val = raw.strip()
    m_double = _QUOTED_DOUBLE_RE.match(val)
    if m_double:
        return _DOUBLE_QUOTE_ESCAPE_RE.sub(
            lambda m: _DOUBLE_QUOTE_ESCAPES[m.group(1)], m_double.group(1)
        )
    m_single = _QUOTED_SINGLE_RE.match(val)
    if m_single:
        return m_single.group(1)
    if val.startswith("#"):
        return ""
    return _INLINE_COMMENT_RE.sub("", val).strip()


def parse_dotenv(text: str, *, source: str = ENV_FILENAME) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a .env file without shell execution."""
    parsed: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("export ", "export\t")):
            line = line[6:].lstrip()
        if "=" not in line:
            raise ConfigError(f"Invalid line {lineno} in {source}: expected KEY=VALUE")
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.match(key):
            raise ConfigError(f"Invalid variable name {key!r} on line {lineno} in {source}")
        val = _parse_dotenv_value(raw_val)
        if val:
            parsed[key] = val
    return parsed


def resolve_dotenv_path(
    repo_root: Path, *, environ: Mapping[str, str] | None = None
) -> Path | None:
    """Resolve .env path, honoring PERFBENCH_ENV_FILE (empty disables)."""
    env = os.environ if environ is None else environ
    if ENV_FILE_VAR in env:
        override = env[ENV_FILE_VAR].strip()
        return Path(override) if override else None
    return repo_root / ENV_FILENAME


def load_dotenv_values(
    repo_root: Path, *, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Read .env values from repo_root without mutating os.environ."""
    path = resolve_dotenv_path(repo_root, environ=environ)
    if path is None or not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Failed to read {path}: {exc}") from exc
    return parse_dotenv(text, source=str(path))


def parse_zones(raw: str | Sequence[str], *, label: str = "zones") -> tuple[str, ...]:
    """Parse comma-separated or repeated zone names in deduplicated order."""
    tokens: list[str] = []
    if isinstance(raw, str):
        tokens.extend(part.strip() for part in raw.split(","))
    else:
        for item in raw:
            tokens.extend(part.strip() for part in str(item).split(","))
    cleaned = [t for t in tokens if t]
    deduped: list[str] = []
    for zone in cleaned:
        if not _ZONE_RE.match(zone):
            raise ConfigError(
                f"Invalid GCP zone {zone!r} in {label}",
                hint="Expected zone format like us-central1-a.",
            )
        if zone not in deduped:
            deduped.append(zone)
    return tuple(deduped)


def _pick_str(
    flag: str | None, env_key: str, environ: Mapping[str, str], dotenv: Mapping[str, str]
) -> str | None:
    if flag is not None and flag.strip():
        return flag.strip()
    env_val = environ.get(env_key, "").strip()
    if env_val:
        return env_val
    dot_val = dotenv.get(env_key, "").strip()
    return dot_val or None


def resolve_run_settings(
    repo_root: Path,
    *,
    project_flag: str | None = None,
    region_flag: str | None = None,
    zones_flag: str | None = None,
    budget_flag: float | None = None,
    spot_flag: bool = False,
    on_demand_flag: bool = False,
    environ: Mapping[str, str] | None = None,
) -> RunSettings:
    """Resolve GCP settings with strict precedence: flag > environ > .env > default."""
    if spot_flag and on_demand_flag:
        raise ConfigError("Cannot pass both --spot and --on-demand")

    env = os.environ if environ is None else environ
    dotenv = load_dotenv_values(repo_root, environ=env)

    project = _pick_str(project_flag, "GCP_PROJECT", env, dotenv)
    region = _pick_str(region_flag, "GCP_REGION", env, dotenv) or "us-central1"
    if not _REGION_RE.match(region):
        raise ConfigError(f"Invalid GCP region {region!r}", hint="Expected e.g. us-central1.")

    raw_zones = _pick_str(zones_flag, "GCP_ZONES", env, dotenv)
    zones = parse_zones(raw_zones, label="GCP_ZONES / --zones") if raw_zones else ()

    raw_budget = _pick_str(
        str(budget_flag) if budget_flag is not None else None,
        "BENCH_BUDGET_USD",
        env,
        dotenv,
    )
    budget_usd = 5.0
    if raw_budget is not None:
        try:
            budget_usd = float(raw_budget)
        except ValueError as exc:
            raise ConfigError(f"Invalid BENCH_BUDGET_USD value {raw_budget!r}") from exc
    if budget_usd <= 0:
        raise ConfigError(f"Budget must be > 0 USD, got {budget_usd}")

    if on_demand_flag:
        provisioning = "on_demand"
    elif spot_flag:
        provisioning = "spot"
    else:
        raw_prov = _pick_str(None, "BENCH_PROVISIONING", env, dotenv) or "spot"
        norm_prov = raw_prov.lower().replace("-", "_")
        if norm_prov not in ("spot", "on_demand"):
            raise ConfigError(
                f"Invalid BENCH_PROVISIONING {raw_prov!r}; expected 'spot' or 'on_demand'"
            )
        provisioning = norm_prov

    return RunSettings(
        project=project,
        region=region,
        zones=zones,
        budget_usd=budget_usd,
        provisioning=provisioning,
    )


def require_project(
    settings: RunSettings,
    *,
    stdin: TextIO | None = None,
    stderr: TextIO | None = None,
) -> str:
    """Return configured GCP project or prompt interactively when attached to a TTY."""
    if settings.project:
        return settings.project
    in_stream = sys.stdin if stdin is None else stdin
    err_stream = sys.stderr if stderr is None else stderr
    if hasattr(in_stream, "isatty") and in_stream.isatty():
        err_stream.write("GCP project ID (set GCP_PROJECT in .env or --project): ")
        err_stream.flush()
        entered = in_stream.readline().strip()
        if entered:
            return entered
    raise ConfigError(
        "GCP project ID is required.",
        hint="Pass --project <id>, export GCP_PROJECT, or set GCP_PROJECT in .env.",
    )
