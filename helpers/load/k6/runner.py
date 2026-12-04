"""Execute the pinned k6 container image and convert output to contract 8.2.

Standard library only (Python 3.10+).
"""

from __future__ import annotations

import math
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any

from helpers.common.errors import BenchError
from helpers.common.jsonio import dumps_json, write_json
from helpers.load.k6.convert import convert_k6_output

# Repository or unpacked bundle root (`helpers/load/k6/runner.py` -> 3 levels up).
_BUNDLE_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_TAG_VERSION_RE = re.compile(r":v?([0-9][A-Za-z0-9._-]*)@")


def _extract_k6_version(image: str) -> str:
    m = _TAG_VERSION_RE.search(image)
    if m:
        return m.group(1)
    if ":" in image and "@" not in image:
        return image.rsplit(":", 1)[1].lstrip("v")
    return "unknown"


def _fmt_duration(seconds: float) -> str:
    ms = int(round(seconds * 1000.0))
    if ms % 1000 == 0:
        return f"{ms // 1000}s"
    return f"{ms}ms"


def resolve_k6_script(scenario: dict[str, Any], job: dict[str, Any]) -> tuple[Path, Path, str]:
    """Resolve `scenario['script']` to `(mount_dir, script_path, container_rel_path)`.

    Works from both the repository checkout and an unpacked run bundle, while
    rejecting path traversal outside `benchmarks/<slug>/`.
    """
    raw = scenario.get("script")
    if not isinstance(raw, str) or not raw.strip():
        raise BenchError(
            f"Scenario '{scenario.get('name', '?')}' uses driver 'k6' without a 'script' path."
        )

    rel = Path(raw)
    if rel.is_absolute():
        resolved = rel.resolve()
        if not resolved.is_file():
            raise BenchError(f"k6 script not found: {resolved}")
        return resolved.parent, resolved, resolved.name

    slug = str((job.get("benchmark") or {}).get("slug") or "").strip()
    roots = [_BUNDLE_ROOT, Path.cwd()]
    for root in roots:
        if slug:
            bench_dir = (root / "benchmarks" / slug).resolve()
            candidate = (bench_dir / rel).resolve()
            try:
                candidate.relative_to(bench_dir)
            except ValueError as exc:
                raise BenchError(
                    f"k6 script path '{raw}' escapes benchmark directory '{bench_dir}'."
                ) from exc
            if candidate.is_file():
                workload_dir = (bench_dir / "workload").resolve()
                try:
                    rel_in_wl = candidate.relative_to(workload_dir)
                    return workload_dir, candidate, rel_in_wl.as_posix()
                except ValueError:
                    return candidate.parent, candidate, candidate.name

    raise BenchError(
        f"k6 script '{raw}' not found for benchmark '{slug or '?'}'.",
        hint="Ensure workload/<file>.js exists under benchmarks/<slug>/ and is included in the bundle.",
    )


def build_k6_config(scenario: dict[str, Any]) -> dict[str, Any]:
    """Build a k6 JSON `--config` mapping warmup + stages to `ramping-vus` VUs."""
    settle_s = float(scenario.get("settle_s", 0.0))
    req_timeout_ms = int(scenario.get("request_timeout_ms", 1000))
    graceful_stop_s = min(5, max(1, math.ceil(req_timeout_ms / 1000.0)))

    warmup = scenario.get("warmup")
    stages = scenario.get("stages") or []
    if not stages:
        raise BenchError("k6 scenario requires at least one stage.")

    k6_stages: list[dict[str, Any]] = []
    if isinstance(warmup, dict) and float(warmup.get("duration_s", 0.0)) > 0.0:
        w_clients = int(warmup["clients"])
        w_dur = float(warmup["duration_s"])
        start_vus = w_clients
        k6_stages.append({"duration": _fmt_duration(w_dur), "target": w_clients})
    else:
        first_clients = int(stages[0]["clients"])
        start_vus = 0 if settle_s > 0.0 else first_clients

    for st in stages:
        clients = int(st["clients"])
        dur_s = float(st["duration_s"])
        if dur_s <= settle_s:
            raise BenchError(f"k6 stage duration_s ({dur_s}) must exceed settle_s ({settle_s}).")
        if settle_s > 0.0:
            k6_stages.append({"duration": _fmt_duration(settle_s), "target": clients})
            k6_stages.append({"duration": _fmt_duration(dur_s - settle_s), "target": clients})
        else:
            k6_stages.append({"duration": "0s", "target": clients})
            k6_stages.append({"duration": _fmt_duration(dur_s), "target": clients})

    return {
        "noUsageReport": True,
        "scenarios": {
            "perfbench_ramp": {
                "executor": "ramping-vus",
                "startVUs": start_vus,
                "stages": k6_stages,
                "gracefulRampDown": "0s",
                "gracefulStop": f"{graceful_stop_s}s",
            }
        },
    }


def run_k6(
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
    """Run the pinned k6 container image and convert its output to contract 8.2."""
    mount_dir, _, script_name = resolve_k6_script(scenario, job)
    k6_cfg = build_k6_config(scenario)

    scheme = str(target.get("scheme", "http"))
    host = str(target["host"])
    port = int(target["port"])

    env = {
        "PERFBENCH_TARGET_SCHEME": scheme,
        "PERFBENCH_TARGET_HOST": host,
        "PERFBENCH_TARGET_PORT": str(port),
        "PERFBENCH_TARGET_URL": f"{scheme}://{host}:{port}",
        "PERFBENCH_THINK_TIME_MS": str(scenario.get("think_time_ms", 0)),
        "PERFBENCH_THINK_TIME_JITTER": str(scenario.get("think_time_jitter", 0.0)),
        "PERFBENCH_REQUEST_TIMEOUT_MS": str(scenario.get("request_timeout_ms", 1000)),
        "PERFBENCH_SCENARIO_JSON": dumps_json(scenario, compact=True),
    }

    raw_name = str(scenario.get("name") or "scenario")
    safe_name = "".join(ch if ch.isalnum() or ch == "-" else "-" for ch in raw_name.lower())
    cname = f"driver-k6-{safe_name[:20]}-{secrets.token_hex(4)}"

    with tempfile.TemporaryDirectory(prefix="perfbench-k6-work-") as tmp:
        work_dir = Path(tmp)
        write_json(work_dir / "k6_config.json", k6_cfg)
        raw_jsonl = work_dir / "k6_raw.jsonl"

        started_ts = time.time()
        result = runtime.run_foreground(
            image,
            name=cname,
            command=[
                "run",
                "--no-color",
                "--quiet",
                "--no-usage-report",
                "--no-thresholds",
                "--system-tags",
                "status,error,error_code,expected_response,scenario",
                "--config",
                "/work/k6_config.json",
                "--out",
                "json=/work/k6_raw.jsonl",
                f"/workload/{script_name}",
            ],
            env=env,
            nofile=nofile,
            network="host",
            user="0:0",
            mounts=[
                (mount_dir, "/workload", True),
                (work_dir, "/work", False),
            ],
            timeout_s=timeout_s,
        )
        finished_ts = time.time()

        if int(result.exit_code) != 0:
            tail = (result.stderr or result.stdout or "").strip()[-1000:]
            raise BenchError(
                f"k6 exited with status {result.exit_code}: {tail or 'no output'}",
                hint="Inspect the k6 script syntax, target URL env vars, and stderr output.",
            )
        if not raw_jsonl.is_file():
            raise BenchError(
                "k6 completed without writing raw JSON output.",
                hint="Verify the k6 container has write access to /work.",
            )

        config_record = {
            "target": {"scheme": scheme, "host": host, "port": port},
            "script": scenario.get("script"),
            "k6_config": k6_cfg,
            "scenario": scenario.get("name"),
            "interval_s": scenario.get("interval_s", 2),
            "settle_s": scenario.get("settle_s", 0),
            "think_time_ms": scenario.get("think_time_ms", 0),
            "think_time_jitter": scenario.get("think_time_jitter", 0.0),
            "request_timeout_ms": scenario.get("request_timeout_ms", 1000),
            "warmup": scenario.get("warmup"),
            "stages": scenario.get("stages"),
        }
        convert_k6_output(
            raw_jsonl,
            scenario=scenario,
            config_record=config_record,
            out_dir=out_dir,
            driver_version=_extract_k6_version(image),
            started_ts=started_ts,
            finished_ts=finished_ts,
        )
