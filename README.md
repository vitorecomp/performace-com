<p align="center">
  <img src="docs/images/repo-image.png" alt="performace-com logo" width="160">
</p>

# performace-com

A platform for reproducible backend and systems benchmarks on Google Cloud, inspired by stepped-ramp server comparisons (such as Anton Putra's *Zig vs Rust* HTTP benchmark). One command provisions isolated GCP machines with Terraform, runs a stepped client ramp with synchronized host and container telemetry, destroys every cloud resource on exit, records immutable results in Git, and updates a zero-Node GitHub Pages site.

> **Current status:** First GCP run registered: [`20261204-053047-06c7d62`](benchmarks/rust-vs-zig-http/results/20261204-053047-06c7d62/report.md) (`rust-vs-zig-http`, 1 trial, Spot `us-central1-a`). Zone failover, preemption recovery, budget stop, `k6`/`custom`, `vm-tier`, `native`, CI, and GitHub Pages have not been exercised in production yet—see [Verification status](#verification-status) below and [`specs/PLATFORM.md`](specs/PLATFORM.md).

---

## How it works

```mermaid
flowchart LR
    Runner["Local Runner (./run_benchmark.sh)"] -->|"1. Validate & Terraform apply"| VPC["Ephemeral GCP Private VPC (Zero Ingress)"]
    Runner -->|"2. Upload job.json & bundle.tar.gz"| Bus["Ephemeral GCS Bus Bucket"]
    VPC --- SUT["SUT VM (c4-standard-4 Spot)"]
    VPC --- LG["Loadgen VM (c4-standard-16 Spot)"]
    Bus <-->|"Commands, acks, heartbeats, logs"| SUT
    Bus <-->|"Pull bundle, push unit outputs"| LG
    LG -->|"Private RFC1918 stepped ramp"| SUT
    LG -->|"Scrape node_exporter + cgroup (2s)"| SUT
    Bus -->|"3. Collect raw outputs"| Runner
    Runner -->|"4. Always Terraform destroy + audit"| VPC
    Runner -->|"5. Normalize, report, commit"| Git["Git (results/ + SVG + READMEs)"]
    Git -->|"GitHub Actions (pages.yml)"| Pages["GitHub Pages (Vendored ECharts)"]
```

- **Zero-ingress cloud isolation**: Each GCP run creates its own private VPC, subnet, Cloud Router/NAT, GCS bus bucket, least-privilege service account (scoped only to its own bucket), and shielded VMs with OS Login and no external IP addresses.
- **Fair sequential measurement**: Within a trial, every candidate runs sequentially as a fresh container (or `systemd-run` unit in `native` mode) on the **same `sut` VM** with identical CPU, memory, and file-descriptor limits (`1,048,576`). Prometheus runs on `loadgen`—never on `sut`—scraping `node_exporter` and a lightweight on-demand cgroup v2 exporter every 2 seconds.
- **Honest closed-loop reporting**: The built-in Rust driver (`ramp-http`) uses a closed-loop keep-alive model with HDR histograms (1 microsecond resolution). Stage percentiles are never averaged, missing metrics stay `null`, and a candidate is called faster only when the verdict is conclusive. Read [`specs/METHODOLOGY.md`](specs/METHODOLOGY.md) for the full definitions.

---

## Benchmark catalog

<!-- perfbench:begin catalog -->
| Benchmark | Latest Run | Environment | Max RPS within SLO | Verdict | Spec |
| --- | --- | --- | --- | --- | --- |
| [Rust (Actix Web) vs Zig (zzz): HTTP server](benchmarks/rust-vs-zig-http/README.md) | [`20261204-053047-06c7d62`](benchmarks/rust-vs-zig-http/results/20261204-053047-06c7d62/report.md) | c4-standard-4 / c4-standard-16 (us-central1, spot) | Plaintext: Rust · Actix Web: 413,800, Zig · zzz: 349,436<br>JSON: Rust · Actix Web: 399,889, Zig · zzz: 334,308 | Plaintext: Rust · Actix Web +18.4%<br>JSON: Rust · Actix Web +19.6% (1 trial) | [spec](specs/rust-vs-zig-http.md) |
<!-- perfbench:end catalog -->

---

## Quick start

### 1. Prerequisites

- **Local validation, site build, and smoke runs**:
  - Python `3.10+` with `PyYAML` (`./bench` and `./run_benchmark.sh` run directly from the checkout with system Python; `./bench site` uses a built-in stdlib Markdown renderer when the optional `markdown` package is absent)
  - Docker **or** Podman (rootless Podman with cgroup v2 works; `PERFBENCH_CONTAINER_RUNTIME` overrides detection)
  - Terraform `1.5+` (tested locally with `1.15.8`) — optional when passing `--no-terraform`, required for Terraform checks and cloud runs
  - Rust toolchain (`1.96.1`) — only needed if running `helpers/load/ramp-http` unit tests directly on the host
- **Google Cloud runs (optional)**:
  - A GCP project with Compute Engine, Cloud Storage, IAM, and Resource Manager APIs enabled
  - `gcloud` CLI installed with both logins configured (`gcloud auth login` alone is not enough):
    - `gcloud auth login` — used for `gcloud` CLI calls during preflight, cleanup audit / `sweep`, and serial console capture
    - `gcloud auth application-default login` — provides Application Default Credentials (ADC) used by Terraform and the GCS run bus (`GOOGLE_APPLICATION_CREDENTIALS` also works)

No virtual environment is required when `PyYAML` is available in your system Python. To run the unit test suite (`pytest`) or use the `Markdown` package instead of the built-in site renderer, install the optional extras in a Python environment with `pip install -e ".[site,dev]"` (`./bench` automatically uses `.venv/bin/python` when present).

### 2. Configure `.env` (for GCP runs)

Copy `.env.example` to `.env` (git-ignored) and fill in your local values. Precedence is **CLI flag > shell environment > `.env` > default**. Never put project IDs, bucket names, or account emails in tracked files.

```bash
cp .env.example .env
```

Variables supported in `.env`: `GCP_PROJECT`, `GCP_REGION` (default `us-central1`), `GCP_ZONES` (optional comma-separated list; auto-discovered when omitted), `BENCH_BUDGET_USD` (default `5`), and `BENCH_PROVISIONING` (`spot` or `on_demand`, default `spot`).

### 3. Validate and inspect an offline plan (no cloud calls)

```bash
./bench validate --all
./bench plan rust-vs-zig-http
```

`./bench validate` checks benchmark manifests, scenario timing, parity completeness, conformance coverage, pinned Dockerfile base images, spec headings (`specs/TEMPLATE.md`), README marker blocks, pricing snapshots, and Terraform configurations. `./bench plan` prints the exact unit order, estimated measured duration, and compute cost estimate from the committed pricing snapshot without touching GCP.

### 4. Local smoke run (no cloud calls, never published)

Run a full end-to-end smoke check locally in containers using the real agents (unpacked from a run bundle), real load driver, and real Prometheus/exporters on free `127.0.0.1` ports:

```bash
./run_benchmark.sh rust-vs-zig-http --local
```

- `--local` defaults to `--profile smoke` (each unit finishes in under 30 seconds).
- Outputs (`summary.json`, `timeseries.json`, a local-smoke-disclaimed `report.md`, and `charts/*.svg`) are saved under git-ignored `.bench_work/runs/<run_id>/out/` and are **never** registered in Git or published on the site.
- A passing unfiltered local smoke run writes `.bench_work/smoke/<slug>.json`, which is required before a GCP run of that benchmark can start.

### 5. Cloud run *(requires a GCP project and incurs compute charges)*

> **Cloud billing notice:** The commands in this section create real Google Cloud resources in your project. Nothing is created until you type `yes` at the confirmation prompt (or pass `--yes`).

Ensure your git working tree is clean and Step 4 passed, then run:

```bash
./run_benchmark.sh rust-vs-zig-http
```

Useful flags:
- `--trials 3` — run multiple interleaved trials (needed for non-overlapping min/max verdicts and run-to-run spread)
- `--on-demand` — use standard VMs instead of Spot (default is `--spot` with automatic zone failover and whole-trial preemption retry)
- `--budget-usd 5` — override the default `$5` compute spend cap
- `--no-commit` — register files without creating a local Git commit (`--push` pushes after committing)
- `-v` — show full Terraform output (otherwise saved under `.bench_work/runs/<run_id>/logs/`)

### What a cloud run costs and how spend is bounded

Costs are estimated from dated snapshots under `helpers/infra/pricing/` captured from Google Cloud's public pricing pages (`./bench pricing update`). The current snapshot ([`helpers/infra/pricing/gcp-2026-12-04.json`](helpers/infra/pricing/gcp-2026-12-04.json), `us-central1`, **compute list price only; disks and network not included**) lists:

| Role | Default machine | Spot (USD/hr) | On-demand (USD/hr) |
|---|---|---:|---:|
| `sut` | `c4-standard-4` (4 vCPU, 15 GB) | `$0.118315` | `$0.197670` |
| `loadgen` | `c4-standard-16` (16 vCPU, 60 GB) | `$0.473260` | `$0.790680` |
| **Combined `vm-pair`** | | **`$0.591575`** | **`$0.988350`** |

For `rust-vs-zig-http` (1 trial, 4 units, `18.7 min` measured+cooldown + `5.0 min` boot/build allowance = `23.7 min`), `./bench plan rust-vs-zig-http` estimates **`$0.2333 USD`** on Spot (`$0.3898 USD` with `--on-demand`). Run `./bench plan <slug>` (with `--on-demand` or `--trials N`) for any benchmark before running. Four independent guardrails bound cloud spend:

1. **Interactive confirmation**: Before creating anything in GCP, the runner prints project, region, machines, provisioning, time limit, budget cap, and estimated cost (including the `300 s` boot/build allowance), and waits for `yes`.
2. **Spend cap (`--budget-usd`, default `$5`)**: During supervision, elapsed machine time multiplied by list price is checked against the budget cap; crossing it stops the run and destroys infrastructure.
3. **Hard VM auto-delete TTL & bucket lifecycle**: Every VM enforces `max_run_duration = 5400s` (90 minutes) with `instance_termination_action = DELETE`, and the ephemeral GCS bus bucket auto-deletes objects after 2 days.
4. **Always-destroy lifecycle + diagnostics + cleanup audit**: Before destroying infrastructure, the runner saves bus logs/status/heartbeats under `.bench_work/runs/<run_id>/bus/` and serial console logs (`logs/serial-<role>.log`) for any host that never heartbeated. Terraform `destroy` runs on normal exit, failure, `Ctrl-C`, `SIGTERM`, and `SIGHUP` (ignoring repeat signals during teardown), followed by a cleanup audit that exits `3` if any run resource remains.

### 6. Cleanup and recovery *(cloud commands require a GCP project)*

If a run was interrupted abruptly, failed during normalization, or ran with `--keep-infra`:

```bash
./bench destroy <run_id> --yes           # Destroy a specific run and audit leftovers (cloud for GCP runs)
./bench destroy --all --yes              # Destroy all tracked runs under .bench_work/runs/
./bench collect <run_id> --from-disk     # Re-normalize/register from local collected/ cache (no bucket needed)
./bench sweep                            # Read-only audit for any leftover perfbench resources (cloud)
./bench sweep --yes                      # Delete verified leftover perfbench resources (cloud)
```

Cleanup and `sweep` match a cloud resource **only** when both conditions hold: its name starts with `perfbench-` (or service account ID `pb-`) **and** it carries the label `perfbench=true` (or, for label-less resources, a description starting with `perfbench run `). Unrelated resources in the same GCP project are never touched.

### 7. Reports and local site preview (no cloud calls)

```bash
./bench report --check           # Verify derived reports, index.json, and README blocks are fresh
./bench site --out _site         # Build static GitHub Pages site into _site/
./bench site --out _site --serve # Build and serve locally on a free 127.0.0.1 port
```

---

## Repository layout

```text
LICENSE, README.md, AGENTS.md, .env.example, .gitignore, pyproject.toml
bench, run_benchmark.sh        CLI wrapper and single-command lifecycle runner
.github/workflows/             ci.yml (tests, validate, Terraform, Rust, local smoke), pages.yml (Pages deploy)
docs/images/                   Repository and site logo
specs/                         PLATFORM.md (contract), METHODOLOGY.md, INSTRUCTIONS.md, TEMPLATE.md, <slug>.md
results/index.json             Generated catalog across all benchmarks and registered runs
benchmarks/<slug>/             benchmark.yaml, README.md, sut/<candidate>/, workload/scenarios.yaml, results/
helpers/common/                Bus (File + GCS JSON API), process runner, logging, ids, JSON helpers (stdlib only)
helpers/agent/                 Host agents (sut, loadgen, dependency) and container runtime (stdlib only)
helpers/telemetry/             Exporters, Prometheus control, raw sample collector, KPI normalization (stdlib only)
helpers/load/                  drivers.py (stdlib only), validation.py, ramp-http/ (Rust), k6/, custom/
helpers/runner/                CLI, manifest/validation, lifecycle, LocalProvider, results, git ops, scaffold
helpers/runner/gcp/            GcpProvider: preflight, Terraform wrapper, placement, supervise, cleanup, pricing
helpers/infra/                 Terraform modules (network, storage, vm-pair, vm-tier), bootstrap.sh, pricing/
helpers/reporting/             derive.py, charts_svg.py, markdown.py, site_builder.py, _md_fallback.py, vendored ECharts
tests/                         Fast unit tests and @pytest.mark.container tests (synthetic fixtures only)
```

---

## Adding a benchmark

Follow [`specs/INSTRUCTIONS.md`](specs/INSTRUCTIONS.md) and [`AGENTS.md`](AGENTS.md):

1. Scaffold the directory and spec: `./bench new <slug>`
2. Write the specification in `specs/<slug>.md` (keeping all ten headings from [`specs/TEMPLATE.md`](specs/TEMPLATE.md)).
3. Implement candidates under `benchmarks/<slug>/sut/`, complete `benchmark.yaml` (including `parity` and `conformance`) and `workload/scenarios.yaml` (including the `smoke` profile).
4. Validate and smoke-test locally: `./bench validate <slug>` and `./run_benchmark.sh <slug> --local`.
5. Run on GCP only when ready to incur cloud compute charges (`./run_benchmark.sh <slug>`).

---

## Verification status

Mirrors Section 0 of [`specs/PLATFORM.md`](specs/PLATFORM.md). A column moves to `yes` (or `partial`, naming the `run_id` and exact scope) only when that area has actually been executed in that environment.

| Area | Written | Exercised locally | Exercised in CI | Exercised on GCP |
|---|---|---|---|---|
| Manifest, validation, job resolution | yes | yes | no | n/a |
| Agents and bus (file backend) | yes | yes | no | partial (`20261204-053047-06c7d62`: `sut` and `loadgen` agents; file bus `n/a`) |
| Bus (GCS backend) | yes | n/a | n/a | yes (`20261204-053047-06c7d62`) |
| `ramp-http` load driver | yes | yes | no | yes (`20261204-053047-06c7d62`) |
| `k6` and `custom` drivers | yes | yes | no | no |
| Telemetry and normalization | yes | yes | no | yes (`20261204-053047-06c7d62`) |
| Reports, READMEs, site | yes | yes | no | partial (`20261204-053047-06c7d62`: collection, registration, reports/READMEs; Pages not exercised) |
| Terraform, placement, cleanup | yes | n/a | no | partial (`20261204-053047-06c7d62`: create, bootstrap, destroy, cleanup audit; failover, preemption, budget stop not exercised) |
| `vm-tier` topology and dependency host | yes | yes | no | no |
| `native` execution | yes | yes | no | no |

- **Exercised on GCP (`20261204-053047-06c7d62`)**: Terraform create and destroy, `bootstrap.sh`, GCS bus, `sut` and `loadgen` agents, `ramp-http`, telemetry (`node_exporter`, `cgroup_exporter`, Prometheus, collection, normalization), registration, and cleanup audit.
- **Not yet exercised**: zone failover, preemption recovery, budget stop, `k6`, `custom`, `vm-tier`, `native`, CI, and Pages.

---

## Enabling GitHub Pages

The workflow [`.github/workflows/pages.yml`](.github/workflows/pages.yml) builds the static site with Python only (using vendored Apache ECharts—zero Node.js dependencies and zero CDN requests) and deploys it automatically on every push to `main` (or manual dispatch).

To enable it in your repository:

1. Open **Settings -> Pages** on GitHub.
2. Under **Build and deployment**, set **Source** to **GitHub Actions**.
3. Push to `main` (or trigger **Deploy GitHub Pages** manually from the **Actions** tab).

---

## License

Licensed under the [Apache License 2.0](LICENSE).

The original 2023 OpenShift, Quarkus, Spring, and k6 files that previously lived in this repository remain preserved in Git history at commit `22af736`.
