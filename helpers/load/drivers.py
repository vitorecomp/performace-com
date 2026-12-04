"""Load driver execution interface (contract section 8.1).

Standard library only (Python 3.10+): runs directly on bare loadgen hosts from
the unpacked run bundle.
"""

from __future__ import annotations

import resource
import secrets
import tempfile
import weakref
from pathlib import Path
from typing import Any, Protocol

from helpers.common.errors import BenchError
from helpers.common.jsonio import write_json
from helpers.load.custom.runner import run_custom
from helpers.load.k6.runner import run_k6
from helpers.load.validation import DriverValidationError, validate_driver_output

RAMP_HTTP_DIR = Path(__file__).resolve().parent / "ramp-http"
DESIRED_NOFILE = 1_048_576

# Cache built/pulled driver images per live runtime instance so multi-unit trials
# do not rebuild ramp-http on every unit.
_IMAGE_CACHE: dict[tuple[int, str, str], str] = {}

__all__ = [
    "ContainerRuntime",
    "DriverValidationError",
    "RAMP_HTTP_DIR",
    "build_ramp_http_config",
    "ensure_driver_images",
    "run_driver",
    "validate_driver_output",
]


class ContainerRuntime(Protocol):
    """Structural interface matching helpers.agent.containers.ContainerRuntime."""

    run_id: str

    def build(
        self,
        context_dir: Path,
        *,
        tag: str | None = None,
        slug: str | None = None,
        name: str | None = None,
        dockerfile: str = "Dockerfile",
        labels: dict[str, str] | None = None,
        timeout_s: float = 1800.0,
    ) -> Any: ...

    def pull(
        self,
        image: str,
        *,
        if_missing: bool = False,
        timeout_s: float = 600.0,
    ) -> Any: ...

    def run_foreground(
        self,
        image: str,
        *,
        name: str,
        command: list[str] | None = None,
        entrypoint: str | None = None,
        env: dict[str, str] | None = None,
        cpus: float | None = None,
        memory_mb: int | None = None,
        nofile: int | None = None,
        network: str = "host",
        publish: dict[int, int] | None = None,
        mounts: list[tuple[Path | str, str, bool]] | None = None,
        user: str | None = None,
        workdir: str | None = None,
        labels: dict[str, str] | None = None,
        timeout_s: float = 600.0,
    ) -> Any: ...


def _effective_nofile(desired: int = DESIRED_NOFILE) -> int:
    """Clamp desired nofile to the process hard limit so rootless podman never gets EPERM."""
    try:
        _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError):
        return desired
    if hard == resource.RLIM_INFINITY or hard <= 0:
        return desired
    return min(desired, int(hard))


def _cache_key(runtime: ContainerRuntime, driver_key: str) -> tuple[int, str, str]:
    return (id(runtime), str(getattr(runtime, "run_id", "")), driver_key)


def _remember_image(runtime: ContainerRuntime, driver_key: str, image: str) -> None:
    key = _cache_key(runtime, driver_key)
    _IMAGE_CACHE[key] = image
    try:
        weakref.finalize(runtime, _IMAGE_CACHE.pop, key, None)
    except TypeError:
        pass


def _ensure_ramp_http_image(runtime: ContainerRuntime) -> str:
    key = _cache_key(runtime, "ramp-http")
    cached = _IMAGE_CACHE.get(key)
    if cached:
        return cached
    if not (RAMP_HTTP_DIR / "Dockerfile").is_file():
        raise BenchError(
            f"ramp-http build context is missing at {RAMP_HTTP_DIR}",
            hint="Verify helpers/load/ramp-http/Dockerfile is included in the bundle.",
        )
    res = runtime.build(RAMP_HTTP_DIR, slug="driver", name="ramp-http")
    image = str(res.image)
    _remember_image(runtime, "ramp-http", image)
    return image


def _ensure_pulled_image(runtime: ContainerRuntime, cache_name: str, image: str) -> str:
    key = _cache_key(runtime, cache_name)
    cached = _IMAGE_CACHE.get(key)
    if cached == image:
        return cached
    runtime.pull(image, if_missing=True)
    _remember_image(runtime, cache_name, image)
    return image


def ensure_driver_images(job: dict[str, Any], runtime: ContainerRuntime) -> dict[str, str]:
    """Pre-build or pre-pull container images for every driver referenced by `job`."""
    images: dict[str, str] = {}
    scenarios = job.get("scenarios") or []
    job_images = job.get("images") or {}

    for scenario in scenarios:
        driver = str(scenario.get("driver", "ramp-http"))
        if driver == "ramp-http":
            if "ramp-http" not in images:
                images["ramp-http"] = _ensure_ramp_http_image(runtime)
        elif driver == "k6":
            k6_img = job_images.get("k6")
            if not k6_img:
                raise BenchError(
                    "Job uses driver 'k6' but job.images.k6 is not set.",
                    hint="Pin the k6 image in helpers/telemetry/images.json.",
                )
            if "k6" not in images:
                images["k6"] = _ensure_pulled_image(runtime, "k6", str(k6_img))
        elif driver == "custom":
            custom_img = scenario.get("image")
            if not custom_img:
                raise BenchError(
                    f"Scenario '{scenario.get('name', '?')}' uses driver 'custom' without 'image'.",
                )
            ref = str(custom_img)
            _ensure_pulled_image(runtime, f"custom:{ref}", ref)
            images[f"custom:{scenario.get('name', ref)}"] = ref
        else:
            raise BenchError(
                f"Unknown load driver '{driver}'.",
                hint="Supported drivers are 'ramp-http', 'k6', and 'custom'.",
            )
    return images


def build_ramp_http_config(
    scenario: dict[str, Any],
    target: dict[str, Any],
    *,
    container_out_dir: str = "/out",
    threads: int = 0,
    seed: int = 1,
    connect_timeout_ms: int = 2000,
) -> dict[str, Any]:
    """Translate a resolved job scenario and target dict into a ramp-http JSON config."""
    if not isinstance(target, dict) or "host" not in target or "port" not in target:
        raise BenchError("Driver target must be a dict with 'scheme', 'host', and 'port'.")
    req = scenario.get("request")
    if not isinstance(req, dict) or "path" not in req:
        raise BenchError("Scenario must define a 'request' dict with 'path'.")
    stages = scenario.get("stages")
    if not isinstance(stages, list) or not stages:
        raise BenchError("Scenario must define a non-empty list of expanded 'stages'.")

    return {
        "target": {
            "scheme": str(target.get("scheme", "http")),
            "host": str(target["host"]),
            "port": int(target["port"]),
        },
        "out_dir": container_out_dir,
        "request": {
            "method": str(req.get("method", "GET")),
            "path": str(req["path"]),
            "headers": {str(k): str(v) for k, v in (req.get("headers") or {}).items()},
            "body_b64": req.get("body_b64"),
        },
        "warmup": scenario.get("warmup"),
        "stages": [
            {"clients": int(s["clients"]), "duration_s": s["duration_s"]}
            for s in stages
        ],
        "interval_s": scenario.get("interval_s", 2),
        "settle_s": scenario.get("settle_s", 0),
        "think_time_ms": scenario.get("think_time_ms", 0),
        "think_time_jitter": scenario.get("think_time_jitter", 0.0),
        "request_timeout_ms": int(scenario.get("request_timeout_ms", 1000)),
        "connect_timeout_ms": int(scenario.get("connect_timeout_ms", connect_timeout_ms)),
        "threads": int(scenario.get("threads", threads)),
        "seed": int(scenario.get("seed", seed)),
        "scenario": scenario.get("name"),
    }


def _scheduled_duration_s(scenario: dict[str, Any]) -> float:
    total = 0.0
    warmup = scenario.get("warmup")
    if isinstance(warmup, dict):
        total += float(warmup.get("duration_s", 0.0))
    for st in scenario.get("stages") or []:
        total += float(st.get("duration_s", 0.0))
    return total


def _driver_timeout_s(scenario: dict[str, Any], job: dict[str, Any]) -> float:
    sched_s = _scheduled_duration_s(scenario)
    req_timeout_s = float(scenario.get("request_timeout_ms", 1000)) / 1000.0
    limits = job.get("limits") or {}
    unit_timeout_s = float(limits.get("unit_timeout_s", 420.0))
    return max(unit_timeout_s, sched_s + max(30.0, req_timeout_s * 5.0 + 15.0))


def run_driver(
    scenario: dict[str, Any],
    target: dict[str, Any],
    out_dir: Path,
    *,
    job: dict[str, Any],
    runtime: ContainerRuntime,
) -> None:
    """Run the configured load driver against `target` and validate 8.2 output in `out_dir`."""
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    driver = str(scenario.get("driver", "ramp-http"))
    timeout_s = _driver_timeout_s(scenario, job)
    nofile = _effective_nofile()

    if driver == "ramp-http":
        _run_ramp_http(scenario, target, out_dir, runtime=runtime, nofile=nofile, timeout_s=timeout_s)
    elif driver == "k6":
        k6_img = (job.get("images") or {}).get("k6")
        if not k6_img:
            raise BenchError(
                "Job uses driver 'k6' but job.images.k6 is not set.",
                hint="Pin the k6 image in helpers/telemetry/images.json.",
            )
        image = _ensure_pulled_image(runtime, "k6", str(k6_img))
        run_k6(
            scenario, target, out_dir,
            job=job, runtime=runtime, image=image, nofile=nofile, timeout_s=timeout_s,
        )
    elif driver == "custom":
        custom_img = scenario.get("image")
        if not custom_img:
            raise BenchError(
                f"Scenario '{scenario.get('name', '?')}' uses driver 'custom' without 'image'.",
            )
        image = _ensure_pulled_image(runtime, f"custom:{custom_img}", str(custom_img))
        run_custom(
            scenario, target, out_dir,
            job=job, runtime=runtime, image=image, nofile=nofile, timeout_s=timeout_s,
        )
    else:
        raise BenchError(
            f"Unknown load driver '{driver}'.",
            hint="Supported drivers are 'ramp-http', 'k6', and 'custom'.",
        )

    validate_driver_output(out_dir)


def _run_ramp_http(
    scenario: dict[str, Any],
    target: dict[str, Any],
    out_dir: Path,
    *,
    runtime: ContainerRuntime,
    nofile: int,
    timeout_s: float,
) -> None:
    image = _ensure_ramp_http_image(runtime)
    cfg = build_ramp_http_config(scenario, target, container_out_dir="/out")

    raw_name = str(scenario.get("name") or "scenario")
    safe_name = "".join(ch if ch.isalnum() or ch == "-" else "-" for ch in raw_name.lower())
    cname = f"driver-{safe_name[:24]}-{secrets.token_hex(4)}"

    with tempfile.TemporaryDirectory(prefix="perfbench-driver-cfg-") as tmp:
        cfg_dir = Path(tmp)
        write_json(cfg_dir / "config.json", cfg)

        result = runtime.run_foreground(
            image,
            name=cname,
            command=["--config", "/config/config.json"],
            nofile=nofile,
            network="host",
            mounts=[
                (cfg_dir, "/config", True),
                (out_dir, "/out", False),
            ],
            timeout_s=timeout_s,
        )

    if int(result.exit_code) != 0:
        tail = (result.stderr or result.stdout or "").strip()[-1000:]
        raise BenchError(
            f"ramp-http exited with status {result.exit_code}: {tail or 'no output'}",
            hint="Inspect the driver configuration and target reachability.",
        )
