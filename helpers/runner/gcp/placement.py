"""Multi-zone placement loop and capacity/transient/fatal error classification (contract 14.2)."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from helpers.common.errors import BenchError
from helpers.runner.gcp.terraform import StagedTerraform, TerraformError, TerraformRunner

ErrorKind = Literal["capacity", "transient", "fatal"]

DEFAULT_TRANSIENT_RETRIES = 3
DEFAULT_TRANSIENT_BACKOFF_S = 20.0

# Checked FIRST: errors that retrying or cycling zones in the same region cannot fix
# (auth/permission, billing/API, regional quota, org policy). Note: HTTP 400 / 404
# are NOT placed ahead of _CAPACITY_MARKERS / _TRANSIENT_MARKERS because Compute
# Engine wraps zonal stockouts in HTTP 400 (`ZONE_RESOURCE_POOL_EXHAUSTED`) and
# newly-created service account propagation lag in HTTP 400/404 ("service account
# ... not found"). Genuine bad-request errors fall through to the "fatal" default.
_FATAL_MARKERS: tuple[str, ...] = (
    # Permission / auth / billing / API
    "PERMISSION_DENIED",
    "INSUFFICIENT_PERMISSION",
    "ACCESS_DENIED",
    "FORBIDDEN",
    "UNAUTHENTICATED",
    "BILLING_NOT_ENABLED",
    "API_NOT_ENABLED",
    "SERVICE_DISABLED",
    "ERROR 401",
    "ERROR 403",
    "HTTP 401",
    "HTTP 403",
    # Regional quota (cycling zones in the same region will not fix regional quota)
    "QUOTA_EXCEEDED",
    "EXCEEDED_LIMIT",
    "QUOTA '",
    # Org policy / constraints
    "CONSTRAINT_VIOLATED",
    "CONSTRAINTS/",
    "ORG_POLICY",
    "VIOLATES ORGANIZATION POLICY",
    "REQUIREOSLOGIN",
    "CONSTRAINT ",
    # Explicit invalid-config / conflict codes (not generic HTTP 400/404)
    "INVALID_ARGUMENT",
    "INVALID_VALUE",
    "INVALID_PARAMETER",
    "ALREADY_EXISTS",
    "ERROR 409",
    "INVALID FIELD",
)

# Retryable zonal capacity / stockout markers: move on to the next zone and keep cycling.
_CAPACITY_MARKERS: tuple[str, ...] = (
    "ZONE_RESOURCE_POOL_EXHAUSTED",
    "ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS",
    "STOCKOUT",
    "INSUFFICIENT CAPACITY",
    "NO CAPACITY",
    "DOES NOT HAVE ENOUGH RESOURCES",
    "RESOURCE_EXHAUSTED",
    "TEMPORARILY_UNAVAILABLE",
    "SPOT_CAPACITY",
    "MACHINE TYPE UNAVAILABLE",
)

# Retryable in the SAME zone (3 tries, 20s apart): IAM / service-account propagation
# lag and transient backend errors.
_TRANSIENT_MARKERS: tuple[str, ...] = (
    "IAM PROPAGATION",
    "BACKEND ERROR",
    "INTERNAL ERROR",
    "ERROR 500",
    "ERROR 502",
    "ERROR 503",
    "ERROR 504",
    "SERVICE_UNAVAILABLE",
    "DEADLINE_EXCEEDED",
)


@dataclass(frozen=True)
class PlacementResult:
    """Outputs of a successful placement attempt."""

    zone: str
    epoch: int
    attempts: int
    outputs: dict[str, Any]


def _is_transient_service_account_error(upper: str) -> bool:
    return "SERVICE ACCOUNT" in upper and any(
        tok in upper for tok in ("NOT FOUND", "DOES NOT EXIST", "NOT_FOUND")
    )


def classify_terraform_error(error_text: str) -> ErrorKind:
    """Classify a Terraform/GCP apply error as 'capacity', 'transient', or 'fatal'.

    - Fatal markers (permission, quota, org policy, invalid config) take strict
      precedence so non-retryable errors always stop at once.
    - Capacity errors cycle to the next zone.
    - Transient errors (e.g. freshly created service account propagation lag)
      retry in the same zone (3 tries, 20 s apart).
    """
    upper = error_text.upper()
    if any(tok in upper for tok in _FATAL_MARKERS):
        return "fatal"
    if any(tok in upper for tok in _CAPACITY_MARKERS):
        return "capacity"
    if _is_transient_service_account_error(upper) or any(
        tok in upper for tok in _TRANSIENT_MARKERS
    ):
        return "transient"
    return "fatal"


def _short_reason(error_text: str) -> str:
    for line in error_text.splitlines():
        cleaned = line.strip().lstrip("│ ").strip()
        if not cleaned or cleaned.startswith(("Error:", "with ", "on ", "resource ")):
            continue
        return cleaned[:160]
    first = next((ln.strip() for ln in error_text.splitlines() if ln.strip()), "unknown error")
    return first[:160]


def order_zones(zones: Sequence[str], *, avoid_zone: str | None = None) -> list[str]:
    """Return unique zones; if avoid_zone is set, move it to the end of the cycle."""
    unique: list[str] = []
    for z in zones:
        cleaned = z.strip()
        if cleaned and cleaned not in unique:
            unique.append(cleaned)
    if avoid_zone and avoid_zone in unique and len(unique) > 1:
        unique = [z for z in unique if z != avoid_zone] + [avoid_zone]
    return unique


def provision_with_failover(
    tf: TerraformRunner,
    staged: StagedTerraform,
    *,
    base_vars: Mapping[str, Any],
    zones: Sequence[str],
    epoch: int,
    log_dir: Any = None,
    verbose: bool = False,
    avoid_zone: str | None = None,
    max_rounds: int = 0,
    backoff_s: float = 15.0,
    transient_retries: int = DEFAULT_TRANSIENT_RETRIES,
    transient_backoff_s: float = DEFAULT_TRANSIENT_BACKOFF_S,
    deadline_monotonic: float | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    emit: Callable[[str], None] | None = None,
) -> PlacementResult:
    """Apply Terraform across candidate zones until placed or a fatal error/limit hits.

    - Capacity errors log one line per attempt, move to the next zone, and keep
      cycling (sleeping ``backoff_s`` between full rounds) until placed or
      ``deadline_monotonic`` / ``max_rounds`` (when > 0) is reached.
    - Transient errors (such as newly-created service account propagation lag)
      retry in the same zone up to ``transient_retries`` attempts,
      ``transient_backoff_s`` apart, before failing loudly.
    - Permission, quota, org policy, and bad-request errors stop at once with
      the provider's message.
    """
    ordered = order_zones(zones, avoid_zone=avoid_zone)
    if not ordered:
        raise BenchError(
            "No candidate GCP zones available for placement.",
            hint="Verify --zones or check machine type availability in your chosen region.",
        )

    provisioning = str(base_vars.get("provisioning") or "spot")
    max_transient = max(1, transient_retries)
    attempts = 0
    round_idx = 0
    last_err: TerraformError | None = None

    while max_rounds <= 0 or round_idx < max_rounds:
        if round_idx > 0:
            if deadline_monotonic is not None and clock_fn() >= deadline_monotonic:
                break
            if backoff_s > 0:
                wait = backoff_s
                if deadline_monotonic is not None:
                    wait = min(wait, max(0.0, deadline_monotonic - clock_fn()))
                if wait > 0:
                    sleep_fn(wait)

        for zone in ordered:
            if deadline_monotonic is not None and clock_fn() >= deadline_monotonic:
                break
            transient_tries = 0
            while True:
                if deadline_monotonic is not None and clock_fn() >= deadline_monotonic:
                    break
                attempts += 1
                if emit is not None:
                    emit(
                        f"[placement] attempt {attempts}: trying {zone} "
                        f"(epoch {epoch}, {provisioning})"
                    )
                tf_vars = dict(base_vars)
                tf_vars["zone"] = zone
                tf_vars["epoch"] = epoch
                try:
                    outputs = tf.apply(
                        staged,
                        tf_vars,
                        log_dir=log_dir,
                        tag=f"e{epoch}-a{attempts}-{zone}",
                        verbose=verbose,
                    )
                    return PlacementResult(
                        zone=zone,
                        epoch=epoch,
                        attempts=attempts,
                        outputs=outputs,
                    )
                except TerraformError as exc:
                    last_err = exc
                    raw_text = exc.output or exc.message
                    kind = classify_terraform_error(raw_text)
                    if kind == "fatal":
                        raise BenchError(
                            f"Provisioning stopped in {zone} (non-retryable error): {exc.message}",
                            hint=exc.hint
                            or "Fix the permission, quota, policy, or configuration error and retry.",
                        ) from exc
                    if kind == "transient":
                        transient_tries += 1
                        if transient_tries >= max_transient:
                            raise BenchError(
                                f"Provisioning failed in {zone} after {transient_tries} transient "
                                f"attempt(s): {exc.message}",
                                hint=exc.hint
                                or "Retry the run; if service account IAM propagation keeps failing, check IAM permissions.",
                            ) from exc
                        if emit is not None:
                            emit(
                                f"[placement] {zone} hit transient error "
                                f"({transient_tries}/{max_transient}): {_short_reason(raw_text)}; "
                                f"retrying same zone in {int(transient_backoff_s)}s."
                            )
                        if transient_backoff_s > 0:
                            wait = transient_backoff_s
                            if deadline_monotonic is not None:
                                wait = min(wait, max(0.0, deadline_monotonic - clock_fn()))
                            if wait > 0:
                                sleep_fn(wait)
                        continue
                    # Capacity error: move to next zone
                    if emit is not None:
                        emit(
                            f"[placement] {zone} unavailable (capacity): "
                            f"{_short_reason(raw_text)}; trying next zone."
                        )
                    break

        round_idx += 1
        if deadline_monotonic is not None and clock_fn() >= deadline_monotonic:
            break

    detail = _short_reason(last_err.output or last_err.message) if last_err else "no capacity"
    raise BenchError(
        f"Could not place machines after {attempts} attempt(s) across {', '.join(ordered)}: {detail}",
        hint="Retry later, add zones with --zones, or pass --on-demand.",
    )
