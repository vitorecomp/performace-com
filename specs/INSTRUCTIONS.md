# Instructions for Adding a Benchmark

This playbook walks through adding a new benchmark to `performace-com`. Read `AGENTS.md`, `specs/PLATFORM.md`, and `specs/TEMPLATE.md` before starting.

A benchmark owns **only** `benchmarks/<slug>/` and `specs/<slug>.md`. If two benchmarks would both need a shared helper, driver, or Terraform change, put it in `helpers/` (and update `specs/PLATFORM.md` if the contract changes).

---

## Step 1: Decide the design first

Before creating files or writing candidate code, choose a slug matching `^[a-z0-9]+(-[a-z0-9]+)*$` (lowercase letters, digits, hyphens; for example `rust-vs-zig-http`) and decide the answers to the ten required `##` sections of `specs/TEMPLATE.md` in exact order:

1. `Question` — What question are you answering? What is out of scope?
2. `Candidates` — Which implementations, exact pinned versions, and build flags?
3. `Workload` — What scenarios, requests, think time, warm-up, ramp stages, and SLO?
4. `Fairness` — How are candidates kept doing identical work?
5. `Environment` — Which topology (`vm-pair` or `vm-tier`), arch (`amd64` or `arm64`), machine types, and resource limits?
6. `Metrics and verdict` — Headline KPI (`max_rps_within_slo`), SLO thresholds, saturation and verdict rules.
7. `How it was built` — Leave ready to fill chronologically as you build and test.
8. `Verification status` — Leave ready to record only what you actually ran.
9. `Known limits` — Caveats of the load model, workload, and setup.
10. `Runs` — State clearly that no GCP run has been recorded yet.

Do not create `specs/<slug>.md` by hand first: `./bench new <slug>` creates both `benchmarks/<slug>/` and `specs/<slug>.md` and refuses to overwrite either if it already exists.

---

## Step 2: Scaffold with `./bench new <slug>` and write the spec

Generate the initial directory layout and spec file:

```bash
./bench new <slug>
```

This creates:
- `benchmarks/<slug>/benchmark.yaml`
- `benchmarks/<slug>/workload/scenarios.yaml`
- `benchmarks/<slug>/README.md` (with the `<!-- perfbench:begin results -->` ... `<!-- perfbench:end results -->` block)
- `benchmarks/<slug>/sut/cand-a/` and `benchmarks/<slug>/sut/cand-b/` (placeholder `Dockerfile` and `server.py`)
- `specs/<slug>.md` (initialized from `specs/TEMPLATE.md`)

Write your answers from Step 1 into the generated `specs/<slug>.md` before writing candidate code, keeping all ten `##` headings in exact order, and replace the placeholder `cand-a` / `cand-b` directories with your real candidate names (also matching `^[a-z0-9]+(-[a-z0-9]+)*$`).

---

## Step 3: Implement the candidates (`benchmarks/<slug>/sut/<candidate>/`)

Each candidate in `benchmark.yaml` uses either `source: sut/<candidate>` or a digest-pinned public `image: registry/name@sha256:...` (never both).

For `execution: container` (default):
- **Pin every base image** in every `Dockerfile` `FROM` line by explicit tag or `@sha256` digest—never `:latest` or an unpinned tag. Look up current versions and digests at the source registry; do not guess from memory.
- **Commit lock files** (`Cargo.lock`, `go.sum`, `package-lock.json`, etc.) so builds are reproducible.
- **Keep final images small** (multi-stage builds) and run as a **non-root user** where practical.
- **Listen on `sut.port`** (default `8080`, bound to `0.0.0.0`) and honor shared configuration such as `WORKERS` matching the SUT vCPU count.
- **Disable per-request access logging** in all candidates.
- **Match concurrency limits to the workload**: ensure listen backlog, max connections, worker/event-loop limits, and file descriptors accommodate at least the highest client count in your ramp. For high-concurrency servers, prove this locally with a short idle keep-alive connection script (under 60 seconds, on a free `127.0.0.1` port).
- **Do identical work**: never pre-serialize, cache, or skip work in one candidate that another candidate computes on each request. Return byte-identical response bodies for every scenario.

For `execution: native`:
- Put `build.sh` and `run.sh` in `sut/<candidate>/` instead of a `Dockerfile` (`specs/PLATFORM.md` section 7.5). On the host, `build.sh` runs once during the `build` phase and `run.sh` runs per unit inside a transient `systemd-run` unit (`CPUQuota`, `MemoryMax`, `MemorySwapMax=0`, `LimitNOFILE`). In local `published` mode, `sut` assigns a free `127.0.0.1` port and passes it in `PORT` and `PERFBENCH_PORT`.

For `topology.kind: vm-tier`:
- Declare backing services in `dependencies` (each with a digest-pinned `image`, `port`, `env`, `readiness` via `{tcp: <port>}` or `{http: {port, path}}`, and `reset: {command: [...]}`). The `dependency` agent runs each service's `reset` command before every unit and exposes `PERFBENCH_DEP_<NAME>_HOST` and `PERFBENCH_DEP_<NAME>_PORT` to candidates (using an own-run bridge network `perfbench-<run_id>-net` in local `published` mode; see `specs/PLATFORM.md` section 7.4).

---

## Step 4: Author `benchmark.yaml`

Fill `benchmarks/<slug>/benchmark.yaml` matching `specs/PLATFORM.md` section 3.1:

- `schema_version: 1` and `slug` equal to the directory name.
- `title`, `summary`, `question`, `tags`, and optional `inspired_by`.
- `topology`: `kind` (`vm-pair` or `vm-tier`), `arch` (`amd64` or `arm64`), and `hosts` (`sut`, `loadgen`, and `dependency` for `vm-tier`). Default machine pair: `sut: c4-standard-4` and `loadgen: c4-standard-16`.
- `sut`: `execution`, `port`, `resources` (`cpus`, `memory_mb` — must fit inside the `sut` machine type), `readiness` (`path`, `status`, `timeout_s`), and shared `env`.
- `candidates` (two or more): `name`, `display_name`, `language`, `language_version` (must match Dockerfile), `framework`, `framework_version` (must match lock file), optional hex `color`, `source` or digest-pinned `image`, per-candidate `env`, and `tuning`.

---

## Step 5: Fill the parity matrix (`parity`)

`benchmark.yaml` MUST include these five parity rows (additional rows are allowed):

- `build` — build optimization flags and toolchain pinning
- `concurrency` — worker threads / event loops
- `resources` — container/unit CPU and memory limits
- `workload` — identical requests and byte-identical response bodies
- `tuning` — non-default settings (connection caps, backlog, allocator, etc.)

Each row has **either** `same: "<shared description>"` **or** `values: {<candidate>: "<value>", ...}` covering every candidate and no others.

Verify every row line-by-line against the actual candidate source files and Dockerfiles. If an implementation detail differs between candidates (for example, a framework's default response headers), state it plainly in `parity` and in `specs/<slug>.md` under `## Fairness`.

---

## Step 6: Define conformance checks (`conformance`)

Every scenario request (`method` + `path`) in `workload/scenarios.yaml` MUST be covered by an entry in `conformance`:

- `status`: expected HTTP status code.
- Exactly one body matcher: `body` (exact string), `json` (parsed JSON equality), or `body_sha256` (hex SHA-256 of raw response bytes).
- Optional `headers`: map of lowercase header names to required prefixes (for example `content-type: "text/plain"` or `content-type: "application/json"`).

During development, build each candidate image locally with `podman` or `docker` (remember the safety rules: label `perfbench=true`, name `perfbench-...`, bind a free `127.0.0.1` port, clean up only your own container), `curl -i` every scenario endpoint, verify bodies match byte-for-byte, and record each candidate's response headers and sizes in `specs/<slug>.md`.

---

## Step 7: Author `workload/scenarios.yaml` and the `smoke` profile

Define scenarios following `specs/PLATFORM.md` section 3.2:

- **Driver**:
    - `ramp-http` — built-in closed-loop HTTP/1.1 Rust driver with per-client sleep-overshoot compensation (`think_time_ms_actual`) and HDR histograms.
    - `k6` — supply `script: workload/<file>.js`. Runs the pinned `grafana/k6` image from `helpers/telemetry/images.json` with `ramping-vus` stages, passes `PERFBENCH_TARGET_SCHEME`, `PERFBENCH_TARGET_HOST`, `PERFBENCH_TARGET_PORT`, `PERFBENCH_TARGET_URL`, `PERFBENCH_THINK_TIME_MS`, `PERFBENCH_THINK_TIME_JITTER`, `PERFBENCH_REQUEST_TIMEOUT_MS`, and `PERFBENCH_SCENARIO_JSON`, and converts `--out json` into separate interval and stage HDR histograms.
    - `custom` — supply a digest-pinned `image` and `command: [...]`. Runs with `PERFBENCH_TARGET_SCHEME`, `PERFBENCH_TARGET_HOST`, `PERFBENCH_TARGET_PORT`, `PERFBENCH_OUT_DIR=/out`, `PERFBENCH_SCENARIO_JSON`, and an optional read-only `/workload` mount; the command must write contract 8.2 `summary.json` and `intervals.jsonl` into `PERFBENCH_OUT_DIR`.
- **Stage timing invariant**: every stage (in both full and smoke profiles) must satisfy:
  `duration_s >= settle_s + 2 * interval_s`
- **Ramp definition**: use `stages: {ramp: {from_clients: ..., to_clients: ..., steps: ..., duration_s: ...}}` for a linear ramp, or an explicit list `stages: [{clients: ..., duration_s: ...}, ...]`.
- **SLO**: set `slo: {p99_ms: ..., max_error_rate: ...}`.
- **Required `profiles.smoke`**: merged over `defaults`, with its `stages` replacing every scenario's stages. Every unit under `smoke` MUST finish in **under 30 seconds** (enforced by `./bench validate`).
- If the full stage ramp has not yet been calibrated on GCP, note in `specs/<slug>.md` that the stage plan is provisional until the first cloud run.

---

## Step 8: Validate and inspect the offline plan

Run validation and the offline cost/duration plan (zero cloud calls):

```bash
./bench validate <slug>
./bench validate --all
./bench plan <slug>
```

`./bench validate` checks manifest and scenario parsing, parity completeness, conformance coverage, candidate sources and pinned Dockerfile base images, pricing snapshot presence (`WARN` if a machine type is absent), spec headings against `specs/TEMPLATE.md`, the `results` block in `benchmarks/<slug>/README.md`, and `terraform validate` for the topology. Any `FAIL` exits `2`.

If `./bench report --check` reports stale catalog entries (for example, `results/index.json` or the root `README.md` catalog block does not yet list your new benchmark), refresh derived files and re-check:

```bash
./bench report
./bench report --check
./bench site --out _site
```

---

## Step 9: Run the local smoke test

Run the full local pipeline through the unpacked bundle, real `sut` and `loadgen` agents, real driver, real exporters/Prometheus, and normalization:

```bash
./run_benchmark.sh <slug> --local
```

Notes:
- `--local` defaults to `--profile smoke` and runs on free `127.0.0.1` ports.
- Outputs (`summary.json`, `timeseries.json`, a local-smoke-disclaimed `report.md`, and `charts/*.svg`) are written under `.bench_work/runs/<run_id>/out/` and are **never** registered into `benchmarks/<slug>/results/` or committed.
- A passing unfiltered local run (without `--scenario` or `--candidate` filters) records `.bench_work/smoke/<slug>.json`, which is required before any GCP run can start.
- **Never publish local benchmark numbers** in `specs/<slug>.md`, `README.md`, or reports—local hardware is shared and unisolated.

Also run the fast test suite to confirm nothing was broken:

```bash
pytest -q -m "not container"
```

---

## Step 10: Cloud run (only with the owner's go-ahead)

**Agents MUST NOT execute GCP runs, `gcloud`, or `terraform apply` without explicit authorization from the repository owner.**

When the owner approves (or runs it themselves):

1. Ensure `git status` is clean (dirty trees cannot register results) and `.env` (or `--project`) is configured.
2. Ensure the local smoke check in Step 9 passed on the exact current benchmark and `helpers/` content.
3. Run:
   ```bash
   ./run_benchmark.sh <slug>
   ```
   (Requires a GCP project and incurs compute charges. The runner prints the project, region, machines, provisioning, time limit, budget cap, and estimated cost—including a stated 300 s boot/build allowance—and waits for `yes` before creating anything.)
4. On completion, the runner downloads all raw unit files named by trial markers into `.bench_work/runs/<run_id>/collected/`, saves pre-destroy diagnostics (`bus/` and `logs/serial-<role>.log` for hosts without a heartbeat), destroys all cloud resources (also guaranteed on failure, `SIGINT`, `SIGTERM`, and `SIGHUP`), audits cleanup, normalizes and registers immutable `summary.json` and `timeseries.json`, regenerates `report.md`, SVGs, `latest.json`, `results/index.json`, and the README blocks, and creates one scoped results commit (unless `--no-commit` is passed). If normalization or registration needs to be retried after the bucket is gone, `./bench collect <run_id> --from-disk` normalizes from `collected/` on disk alone.

---

## Step 11: Complete "How it was built" and "Verification status"

Before finishing your branch, update `specs/<slug>.md`:

- **`## How it was built`**: write a factual, chronological log of what you decided, which upstream versions you checked, what failed, what you fixed for parity or connection limits, and what you tested. Do not paste local throughput/latency numbers.
- **`## Verification status`**: record honestly what was verified at each level from `specs/PLATFORM.md` section 17 (*not yet exercised*, *exercised locally*, *exercised in CI*, or *exercised on GCP (`<run_id>`)*). Explicitly state what has **not** been run yet (for example, GCP execution).
- **`## Runs`**: until a GCP run is registered, state explicitly that no GCP run has been recorded yet.

---

## Step 12: What a reviewer will check

Expect a reviewer to verify these items in priority order:

1. **Safety**: No cloud calls without approval; no fixed localhost ports; no unmanaged containers or `prune` / `-a` commands; zero project IDs, bucket names, emails, hostnames, or workstation paths in tracked files.
2. **Fairness**: Both candidates do identical work; no hidden caching or request logging; connection/backlog/FD limits handle the peak ramp; every row in `parity` is true against the code; every scenario request is covered by `conformance`.
3. **Honesty**: Every version, base image tag/digest, and price was checked at its source; no invented numbers or results; `Verification status` claims only what was actually run.
4. **Gates & determinism**: `./bench validate --all` passes (`0` failures), `./bench report --check` passes, `./bench site` builds cleanly, `pytest -q -m "not container"` passes, and `./run_benchmark.sh <slug> --local` completes cleanly with zero leftover `perfbench` containers.
