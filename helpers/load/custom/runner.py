"""Execute a benchmark-provided custom load driver container (contract 8.4).

Standard library only (Python 3.10+).
"""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any

from helpers.common.errors import BenchError
from helpers.common.jsonio import dumps_json

_BUNDLE_ROOT = Path(__file__).resolve().parent.parent.parent.parent


def build_custom_env(
    scenario: dict[str, Any],
    target: dict[str, Any],
    *,
    container_out_dir: str = "/out",
) -> dict[str, str]:
    """Build the contract 8.4 environment variables for a custom load driver."""
    if not isinstance(target, dict) or "host" not in target or "port" not in target:
        raise BenchError("Custom driver target must be a dict with 'host' and 'port'.")
    return {
        "PERFBENCH_TARGET_SCHEME": str(target.get("scheme", "http")),
        "PERFBENCH_TARGET_HOST": str(target["host"]),
        "PERFBENCH_TARGET_PORT": str(int(target["port"])),
        "PERFBENCH_OUT_DIR": container_out_dir,
        "PERFBENCH_SCENARIO_JSON": dumps_json(scenario, compact=True),
    }


def _optional_workload_mount(job: dict[str, Any]) -> tuple[Path, str, bool] | None:
    slug = str((job.get("benchmark") or {}).get("slug") or "").strip()
    if not slug:
        return None
    for root in (_BUNDLE_ROOT, Path.cwd()):
        wdir = (root / "benchmarks" / slug / "workload").resolve()
        if wdir.is_dir():
            return (wdir, "/workload", True)
    return None


def run_custom(
    scenario: dict[str, Any],
    target: dict[str, Any],
    out_dir: Path,
    *,
    job: dict[str, Any],
    runtime: Any,
    image: str,
    nofile: int,
    timeout_s: float,
) -> None:
    """Run `scenario['command']` in `image` with contract 8.4 env vars and `/out` mount."""
    cmd_raw = scenario.get("command")
    if (
        not isinstance(cmd_raw, list)
        or not cmd_raw
        or not all(isinstance(part, str) for part in cmd_raw)
    ):
        raise BenchError(
            f"Scenario '{scenario.get('name', '?')}' uses driver 'custom' without a valid 'command' list."
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    # Allow non-root users inside arbitrary custom images to write contract 8.2 files.
    try:
        out_dir.chmod(0o777)
    except OSError:
        pass

    env = build_custom_env(scenario, target, container_out_dir="/out")
    mounts: list[tuple[Path | str, str, bool]] = [(out_dir, "/out", False)]
    wl_mount = _optional_workload_mount(job)
    if wl_mount is not None:
        mounts.append(wl_mount)

    raw_name = str(scenario.get("name") or "scenario")
    safe_name = "".join(ch if ch.isalnum() or ch == "-" else "-" for ch in raw_name.lower())
    cname = f"driver-custom-{safe_name[:16]}-{secrets.token_hex(4)}"

    result = runtime.run_foreground(
        image,
        name=cname,
        command=list(cmd_raw),
        env=env,
        nofile=nofile,
        network="host",
        mounts=mounts,
        timeout_s=timeout_s,
    )

    if int(result.exit_code) != 0:
        tail = (result.stderr or result.stdout or "").strip()[-1000:]
        raise BenchError(
            f"custom driver exited with status {result.exit_code}: {tail or 'no output'}",
            hint="Verify the custom image command writes summary.json and intervals.jsonl to PERFBENCH_OUT_DIR.",
        )
