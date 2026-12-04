"""CLI entry point: `python3 -m helpers.agent <sut|loadgen|dependency> --bus <url> [--work-dir <dir>]`."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import sys
import tempfile

from helpers.agent.dependency import run_dependency
from helpers.agent.loadgen import run_loadgen
from helpers.agent.sut import run_sut
from helpers.common.bus import open_bus
from helpers.common.errors import BenchError


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python3 -m helpers.agent",
        description="Benchmark host agent (sut, loadgen, or dependency).",
    )
    parser.add_argument("role", choices=("sut", "loadgen", "dependency"), help="Host agent role.")
    parser.add_argument("--bus", required=True, help="Bus URL (file:///abs/dir or gs://bucket/prefix).")
    parser.add_argument("--work-dir", default=None, help="Temporary working directory for logs and scratch files.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    owns_work_dir = args.work_dir is None
    work_dir = Path(args.work_dir) if args.work_dir else Path(tempfile.mkdtemp(prefix=f"perfbench-{args.role}-"))
    work_dir.mkdir(parents=True, exist_ok=True)
    work_dir.chmod(0o755)
    bundle_root = Path(__file__).resolve().parents[2]

    try:
        bus = open_bus(args.bus)
        job = bus.wait_json("job.json", timeout_s=60.0, poll_s=1.0)
        epoch_doc = bus.wait_json("control/epoch.json", timeout_s=60.0, poll_s=1.0)
        if not isinstance(job, dict) or not isinstance(epoch_doc, dict):
            raise BenchError("Invalid job.json or control/epoch.json on bus")

        if args.role == "sut":
            return run_sut(bus, job=job, epoch_doc=epoch_doc, work_dir=work_dir, bundle_root=bundle_root)
        if args.role == "dependency":
            return run_dependency(bus, job=job, epoch_doc=epoch_doc, work_dir=work_dir)
        return run_loadgen(bus, job=job, epoch_doc=epoch_doc, work_dir=work_dir)
    except BenchError as exc:
        for line in exc.format_lines():
            print(line, file=sys.stderr)
        return exc.exit_code
    finally:
        if owns_work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
