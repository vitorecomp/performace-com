"""Identifier generation and validation helpers (run_id, unit_id, slugs)."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from helpers.common.errors import BenchError

NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{7}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


def is_valid_name(value: str) -> bool:
    """Return True if value matches the platform slug/name pattern."""
    return isinstance(value, str) and bool(NAME_RE.match(value))


def validate_name(value: str, *, kind: str = "name") -> str:
    """Validate a benchmark, candidate, or scenario name."""
    if not is_valid_name(value):
        raise BenchError(
            f"Invalid {kind} {value!r}: must match ^[a-z0-9]+(-[a-z0-9]+)*$",
            hint="Use lowercase ASCII letters, digits, and single hyphens only.",
        )
    return value


def validate_run_id(value: str) -> str:
    """Validate a run_id against <YYYYMMDD-HHMMSS>-<7hex>."""
    if not isinstance(value, str) or not RUN_ID_RE.match(value):
        raise BenchError(
            f"Invalid run_id {value!r}: expected <UTC YYYYMMDD-HHMMSS>-<7-char hex>",
        )
    return value


def run_id(commit: str, *, now: datetime | None = None) -> str:
    """Build a 23-char lowercase run_id: <UTC YYYYMMDD-HHMMSS>-<7-char git commit>."""
    cleaned = commit.strip() if isinstance(commit, str) else ""
    if not _HEX_RE.match(cleaned):
        raise BenchError(
            f"Invalid git commit hash {commit!r} for run_id",
            hint="Pass a 7-to-40 character hexadecimal git commit SHA.",
        )
    dt = datetime.now(timezone.utc) if now is None else now
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return f"{dt:%Y%m%d-%H%M%S}-{cleaned[:7].lower()}"


def unit_id(trial: int, scenario: str, candidate: str) -> str:
    """Build a unit_id: t<trial>-<scenario>-<candidate>."""
    if isinstance(trial, bool) or not isinstance(trial, int) or trial < 1:
        raise BenchError(f"Invalid trial number {trial!r}: must be an integer >= 1")
    validate_name(scenario, kind="scenario")
    validate_name(candidate, kind="candidate")
    return f"t{trial}-{scenario}-{candidate}"
