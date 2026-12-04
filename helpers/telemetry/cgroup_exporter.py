"""Prometheus exporter for a single SUT cgroup v2 directory.

Reads cgroup v2 files on demand when scraped; performs zero background work
between scrapes.
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import signal
import sys
import time
from typing import Any


def _escape_label(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
    )


def _read_int(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _read_kv_ints(path: Path) -> dict[str, int] | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    out: dict[str, int] = {}
    for line in lines:
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            out[parts[0]] = int(parts[1])
        except ValueError:
            continue
    return out


def resolve_cgroup_dir(cgroup_value: str, cgroup_root: Path) -> Path:
    """Resolve a cgroup path from `/proc/<pid>/cgroup` or direct path."""
    raw = cgroup_value.strip()
    if not raw:
        return cgroup_root
    candidate_rel = cgroup_root / raw.lstrip("/")
    if candidate_rel.is_dir():
        return candidate_rel
    direct = Path(raw)
    if direct.is_absolute() and direct.is_dir():
        return direct
    return candidate_rel


def _read_pointer(pointer_path: Path) -> tuple[str, str] | None:
    try:
        data: Any = json.loads(pointer_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    candidate = data.get("candidate")
    cgroup = data.get("cgroup")
    if not isinstance(candidate, str) or not isinstance(cgroup, str) or not cgroup.strip():
        return None
    return candidate, cgroup


def render_metrics(
    pointer_path: Path,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> str:
    """Render Prometheus text exposition metrics for the active SUT cgroup."""
    lines: list[str] = [
        "# HELP perfbench_sut_up Whether a benchmark SUT cgroup is active (1) or not (0).",
        "# TYPE perfbench_sut_up gauge",
    ]
    pointer = _read_pointer(pointer_path)
    if pointer is None:
        lines.append('perfbench_sut_up{candidate=""} 0')
        return "\n".join(lines) + "\n"

    candidate, raw_cgroup = pointer
    cand_label = _escape_label(candidate)
    cg_dir = resolve_cgroup_dir(raw_cgroup, cgroup_root)
    if not cg_dir.is_dir():
        lines.append(f'perfbench_sut_up{{candidate="{cand_label}"}} 0')
        return "\n".join(lines) + "\n"

    lines.append(f'perfbench_sut_up{{candidate="{cand_label}"}} 1')

    read_ts = time.time()
    cpu_stat = _read_kv_ints(cg_dir / "cpu.stat")
    if cpu_stat is not None:
        lines.extend([
            "# HELP perfbench_sut_cpu_usage_seconds_total Cumulative CPU time consumed by the SUT cgroup in seconds.",
            "# TYPE perfbench_sut_cpu_usage_seconds_total counter",
        ])
        for mode, key in (("total", "usage_usec"), ("user", "user_usec"), ("system", "system_usec")):
            if key in cpu_stat:
                val = cpu_stat[key] / 1_000_000.0
                lines.append(
                    f'perfbench_sut_cpu_usage_seconds_total{{candidate="{cand_label}",mode="{mode}"}} {val:.6f}'
                )

        throttled_usec = cpu_stat.get("throttled_usec", 0)
        nr_throttled = cpu_stat.get("nr_throttled", 0)
        lines.extend([
            "# HELP perfbench_sut_cpu_throttled_seconds_total Total time tasks in the SUT cgroup were throttled in seconds.",
            "# TYPE perfbench_sut_cpu_throttled_seconds_total counter",
            f'perfbench_sut_cpu_throttled_seconds_total{{candidate="{cand_label}"}} {throttled_usec / 1_000_000.0:.6f}',
            "# HELP perfbench_sut_cpu_throttled_periods_total Total number of throttled enforcement periods.",
            "# TYPE perfbench_sut_cpu_throttled_periods_total counter",
            f'perfbench_sut_cpu_throttled_periods_total{{candidate="{cand_label}"}} {nr_throttled}',
        ])

    mem_current = _read_int(cg_dir / "memory.current")
    mem_stat = _read_kv_ints(cg_dir / "memory.stat")
    mem_peak = _read_int(cg_dir / "memory.peak")

    mem_samples: list[tuple[str, int]] = []
    if mem_current is not None:
        mem_samples.append(("current", mem_current))
    if mem_stat is not None:
        for kind in ("anon", "file", "inactive_file"):
            if kind in mem_stat:
                mem_samples.append((kind, mem_stat[kind]))
        if mem_current is not None and "inactive_file" in mem_stat:
            working_set = max(0, mem_current - mem_stat["inactive_file"])
            mem_samples.append(("working_set", working_set))
    if mem_peak is not None:
        mem_samples.append(("peak", mem_peak))

    if mem_samples:
        lines.extend([
            "# HELP perfbench_sut_memory_bytes SUT cgroup memory usage in bytes.",
            "# TYPE perfbench_sut_memory_bytes gauge",
        ])
        for kind, value in mem_samples:
            lines.append(
                f'perfbench_sut_memory_bytes{{candidate="{cand_label}",kind="{kind}"}} {value}'
            )

    pids = _read_int(cg_dir / "pids.current")
    if pids is not None:
        lines.extend([
            "# HELP perfbench_sut_pids Current number of processes/threads in the SUT cgroup.",
            "# TYPE perfbench_sut_pids gauge",
            f'perfbench_sut_pids{{candidate="{cand_label}"}} {pids}',
        ])

    lines.extend([
        "# HELP perfbench_sut_read_time_seconds Unix timestamp when the SUT cgroup files were read.",
        "# TYPE perfbench_sut_read_time_seconds gauge",
        f'perfbench_sut_read_time_seconds{{candidate="{cand_label}"}} {read_ts:.6f}',
    ])

    return "\n".join(lines) + "\n"


def make_handler(pointer_path: Path, cgroup_root: Path) -> type[BaseHTTPRequestHandler]:
    """Create an HTTP handler bound to the given pointer file and cgroup root."""

    class CgroupMetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/metrics", "/"):
                body = render_metrics(pointer_path, cgroup_root).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/healthz":
                body = b"ok\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    return CgroupMetricsHandler


class _ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_server(
    host: str,
    port: int,
    pointer_path: Path,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> ThreadingHTTPServer:
    """Create an HTTP server for the cgroup exporter."""
    handler = make_handler(pointer_path, cgroup_root)
    return _ReusableHTTPServer((host, port), handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Perfbench cgroup v2 Prometheus exporter")
    parser.add_argument("--port", type=int, required=True, help="TCP port to listen on")
    parser.add_argument("--pointer", type=Path, required=True, help="Path to pointer JSON file")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument(
        "--cgroup-root",
        type=Path,
        default=Path("/sys/fs/cgroup"),
        help="cgroup v2 root directory",
    )
    args = parser.parse_args(argv)

    server = create_server(args.host, args.port, args.pointer, args.cgroup_root)

    def _shutdown(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
