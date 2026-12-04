"""Scaffold a new benchmark and spec passing ./bench validate."""

from __future__ import annotations

from pathlib import Path

from helpers.common.errors import BenchError
from helpers.common.ids import validate_name
from helpers.runner.validate import DEFAULT_SPEC_HEADINGS

_DOCKERFILE_A = """FROM python:3.12-slim
WORKDIR /app
COPY server.py /app/server.py
ENV WORKERS=4
EXPOSE 8080
CMD ["python3", "/app/server.py"]
"""

_DOCKERFILE_B = """FROM python:3.12-slim
WORKDIR /app
COPY server.py /app/server.py
ENV WORKERS=4
EXPOSE 8080
CMD ["python3", "/app/server.py"]
"""

_SERVER_PY = '''"""Minimal placeholder HTTP candidate server for scaffolded benchmarks."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/hello":
            body = b"Hello, world!"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
'''


def scaffold_benchmark(repo_root: Path, slug: str) -> list[Path]:
    """Create benchmarks/<slug>/ and specs/<slug>.md passing ./bench validate."""
    validate_name(slug, kind="slug")
    bench_dir = repo_root / "benchmarks" / slug
    spec_path = repo_root / "specs" / f"{slug}.md"
    if bench_dir.exists():
        raise BenchError(f"Benchmark directory already exists: {bench_dir}")
    if spec_path.exists():
        raise BenchError(f"Benchmark spec already exists: {spec_path}")

    created: list[Path] = []
    title = slug.replace("-", " ").title()

    for cand in ("cand-a", "cand-b"):
        cdir = bench_dir / "sut" / cand
        cdir.mkdir(parents=True, exist_ok=True)
        df = cdir / "Dockerfile"
        df.write_text(_DOCKERFILE_A if cand == "cand-a" else _DOCKERFILE_B, encoding="utf-8")
        srv = cdir / "server.py"
        srv.write_text(_SERVER_PY, encoding="utf-8")
        created.extend([df, srv])

    wdir = bench_dir / "workload"
    wdir.mkdir(parents=True, exist_ok=True)

    bench_yaml = bench_dir / "benchmark.yaml"
    bench_yaml.write_text(
        f"""schema_version: 1
slug: {slug}
title: "{title}"
summary: "Describe what {slug} measures in one line."
question: "Which candidate sustains higher throughput within the target SLO?"
tags: [http]

topology:
  kind: vm-pair
  arch: amd64
  hosts:
    sut:     {{machine_type: c4-standard-4}}
    loadgen: {{machine_type: c4-standard-16}}

sut:
  execution: container
  port: 8080
  resources: {{cpus: 4, memory_mb: 8192}}
  readiness: {{path: /hello, status: 200, timeout_s: 60}}
  env: {{}}

candidates:
  - name: cand-a
    display_name: "Candidate A"
    language: Python
    language_version: "3.12"
    framework: stdlib
    framework_version: "3.12"
    color: "#0D7674"
    source: sut/cand-a
    env: {{WORKERS: "4"}}
    tuning: {{workers: "4"}}
  - name: cand-b
    display_name: "Candidate B"
    language: Python
    language_version: "3.12"
    framework: stdlib
    framework_version: "3.12"
    color: "#D9822B"
    source: sut/cand-b
    env: {{WORKERS: "4"}}
    tuning: {{workers: "4"}}

dependencies: []

conformance:
  - name: hello
    request: {{method: GET, path: /hello}}
    expect:
      status: 200
      body: "Hello, world!"
      headers: {{content-type: "text/plain"}}

parity:
  - {{id: build,       aspect: "Build optimisation",     same: "pinned base image python:3.12-slim"}}
  - {{id: concurrency, aspect: "Worker threads",         same: "4"}}
  - {{id: resources,   aspect: "CPU and memory limit",   same: "4 CPUs, 8192 MB"}}
  - {{id: workload,    aspect: "Requests and responses", same: "identical GET /hello"}}
  - {{id: tuning,      aspect: "Non-default settings",   same: "none"}}
""",
        encoding="utf-8",
    )
    created.append(bench_yaml)

    scen_yaml = wdir / "scenarios.yaml"
    scen_yaml.write_text(
        """schema_version: 1
defaults:
  driver: ramp-http
  interval_s: 2
  settle_s: 3
  think_time_ms: 10
  think_time_jitter: 0.1
  request_timeout_ms: 1000
  idle_sample_s: 5
  cooldown_s: 20
  warmup: {clients: 100, duration_s: 15}
  slo: {p99_ms: 100, max_error_rate: 0.001}
scenarios:
  - name: plaintext
    title: "Plaintext"
    description: "GET /hello returning Hello, world!"
    request: {method: GET, path: /hello}
    stages: {ramp: {from_clients: 100, to_clients: 1000, steps: 4, duration_s: 15}}
profiles:
  smoke:
    defaults:
      interval_s: 1
      settle_s: 1
      idle_sample_s: 1
      cooldown_s: 1
      warmup: {clients: 8, duration_s: 2}
    stages: {ramp: {from_clients: 8, to_clients: 32, steps: 3, duration_s: 4}}
""",
        encoding="utf-8",
    )
    created.append(scen_yaml)

    readme = bench_dir / "README.md"
    readme.write_text(
        f"""# {title}

Spec: [specs/{slug}.md](../../specs/{slug}.md)

<!-- perfbench:begin results -->
No registered GCP benchmark run yet. Run `./bench run {slug} --local` for a local smoke check.
<!-- perfbench:end results -->
""",
        encoding="utf-8",
    )
    created.append(readme)

    spec_path.parent.mkdir(parents=True, exist_ok=True)
    template_path = repo_root / "specs" / "TEMPLATE.md"
    if template_path.is_file():
        tpl = template_path.read_text(encoding="utf-8")
        lines = tpl.splitlines()
        if lines and lines[0].startswith("# "):
            lines[0] = f"# {title}"
        spec_text = "\n".join(lines) + "\n"
    else:
        sections = [f"# {title}", ""]
        for heading in DEFAULT_SPEC_HEADINGS:
            sections.extend([f"## {heading}", "", "TODO.", ""])
        spec_text = "\n".join(sections)
    spec_path.write_text(spec_text, encoding="utf-8")
    created.append(spec_path)
    return created
