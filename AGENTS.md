# Agent Handbook (`performace-com`)

Operational rules for agents working in this repository. The binding technical contract is `specs/PLATFORM.md`. If code and `specs/PLATFORM.md` disagree, fix both in the same commit.

To add a new benchmark, follow `specs/INSTRUCTIONS.md` and `specs/TEMPLATE.md`.

---

## Layout

```text
bench, run_benchmark.sh    CLI wrapper (`python3 -m helpers.runner`) and single-command lifecycle entrypoint
pyproject.toml             Package `helpers` (Python >=3.10; extras `site`, `dev`)
.env.example               Template for git-ignored `.env` (GCP_PROJECT, GCP_REGION, GCP_ZONES, BENCH_BUDGET_USD, BENCH_PROVISIONING)
specs/                     PLATFORM.md (contract), INSTRUCTIONS.md, TEMPLATE.md, METHODOLOGY.md, <slug>.md
benchmarks/<slug>/         benchmark.yaml, README.md, sut/<candidate>/, workload/scenarios.yaml, results/
results/index.json         Derived catalog of all benchmarks and registered GCP runs
helpers/common/            Bus (File + GCS JSON API), proc, logging, ids, JSON helpers  [stdlib only]
helpers/agent/             Host agents: sut, loadgen, dependency, container runtime      [stdlib only]
helpers/telemetry/         Exporters, Prometheus control, collector, KPI normalization   [stdlib only]
helpers/load/              drivers.py [stdlib only], validation.py, ramp-http/ (Rust), k6/, custom/
helpers/runner/            CLI, manifest/validation, lifecycle, LocalProvider, results, git_ops, scaffold
helpers/runner/gcp/        GcpProvider: preflight, Terraform wrapper, placement, supervise, cleanup, pricing
helpers/infra/             Terraform (network, storage, vm-pair, vm-tier), bootstrap.sh, pricing/gcp-*.json
helpers/reporting/         derive.py, charts_svg.py, markdown.py, site_builder.py, _md_fallback.py, vendored ECharts
tests/<area>/              Pytest suites (`tests/fixtures/` & `tests/reporting/site_root/` are synthetic only)
.github/workflows/         ci.yml, pages.yml
```

Git-ignored runtime state: `.bench_work/`, `_site/`, `.env`.

A benchmark owns only `benchmarks/<slug>/` and `specs/<slug>.md`. Shared code belongs in `helpers/`.

---

## Invariants That Must Never Break

1. **Stdlib-only host code**: `helpers/common/`, `helpers/agent/`, `helpers/telemetry/`, and `helpers/load/drivers.py` MUST use Python 3.10+ standard library only (they unpack and run on bare VMs).
2. **Registration and immutability**: Only `gcp` + `full` + clean-git-tree runs may be registered under `benchmarks/<slug>/results/<run_id>/`. `summary.json` and `timeseries.json` are never overwritten. Local and synthetic numbers NEVER enter tracked results, READMEs, or the site.
3. **Deterministic derived artifacts**: `report.md`, `charts/*.svg`, `latest.json`, `results/index.json`, and marked README blocks (`<!-- perfbench:begin NAME -->` ... `<!-- perfbench:end NAME -->`) contain no generation timestamps and must pass `./bench report --check`.
4. **Honest metric math**: Percentiles are never averaged and never taken over other percentiles. Only `ok` (2xx) responses enter latency histograms. Missing values are `null`, never silent zeros. `ramp-http` compensates sleep overshoot (`think_time_ms_actual`) while remaining strictly closed-loop. Saturation uses the 3-branch rule over non-`loadgen_limited` stages (`specs/PLATFORM.md` section 10). A candidate is called "faster" only when `verdict.conclusive` is `true`.
5. **Cloud blast radius and teardown**: Zero external IPs and zero external ingress; per-run VPC/NAT/bucket/least-privilege SA; 20 s IAM wait (`hashicorp/time`) + transient same-zone retry; Spot by default; `max_run_duration = 5400s` (`DELETE`) on every VM; 2-day bucket lifecycle; background heartbeat thread during blocking builds; pre-destroy bus diagnostics (`bus/`) and serial console capture (`logs/serial-<role>.log`); Terraform `destroy` always runs (on success, failure, `SIGINT`, `SIGTERM`, and `SIGHUP`; further signals during destroy are ignored with a notice); cleanup/sweep matches resources ONLY when **both** hold: name starts with `perfbench-` (or SA id `pb-`) **and** label `perfbench=true` (or description `perfbench run `).
6. **CLI UX & zero-dependency site fallback**: Actionable errors raise `BenchError(message, hint=...)`; never print raw tracebacks unless `-v` is passed; missing dynamic imports name the actual failing module. `./bench site` builds even without the optional `markdown` package (built-in stdlib fallback with one stderr notice).

---

## Commands

Commands marked **(cloud)** talk to GCP and require explicit owner approval before running.

```bash
# Validation, planning, and tests (offline, zero cloud calls)
pytest -q -m "not container"                   # Fast unit suite (< 1 min, no containers)
./bench validate --all                         # Validate all manifests, specs, READMEs, Terraform
./bench validate <slug> --no-terraform         # Validate one benchmark without Terraform
./bench plan <slug> [--trials N] [--on-demand] # Offline unit order, duration, compute cost estimate
./bench report --check                         # Verify derived reports/index/READMEs are up to date
./bench report                                 # Regenerate derived reports/index/READMEs
./bench site --out _site                       # Build static GitHub Pages site (add --serve to preview)
./bench new <slug>                             # Scaffold a new benchmark and spec
terraform fmt -check -recursive helpers/infra/ # Check Terraform formatting
cargo test --locked                            # Run inside helpers/load/ramp-http/

# Local end-to-end smoke run (Docker or Podman, zero cloud calls, never registers)
./run_benchmark.sh <slug> --local              # Defaults to --profile smoke; writes smoke gate record

# Cloud operations (cloud — NEVER run without explicit owner approval)
./run_benchmark.sh <slug>                      # Full GCP lifecycle: validate -> apply -> run -> destroy -> register
./bench destroy <run_id> --yes                 # Destroy a run's infra and audit leftovers
./bench sweep                                  # Read-only audit of leftover perfbench GCP resources
./bench sweep --yes                            # Delete verified leftover perfbench GCP resources
./bench collect <run_id> [--from-disk]         # Fetch from bus or re-normalize from local collected/ cache

# Public pricing refresh (HTTPS to public Google Cloud pricing pages; no GCP auth)
./bench pricing update
```

Exit codes: `0` success, `1` failure, `2` validation error, `3` leftovers found.

---

## Safety Rules

- **No cloud runs without the owner's explicit go-ahead.** Never run `gcloud`, `gsutil`, `bq`, `terraform plan/apply/destroy/import/refresh`, `./run_benchmark.sh <slug>` (without `--local`), `./bench destroy` (on GCP runs), `./bench sweep`, or `./bench collect` on GCP without explicit approval. Allowed offline Terraform commands: `terraform fmt`, `terraform init -backend=false`, `terraform validate`.
- **Never touch containers you did not create.** Developer machines run unrelated live services in Docker/Podman. Forbidden outright: `prune` (`system`/`volume`/`network`), `rm -a`, `stop -a`, `kill -a`, `rmi -a`, `pod rm -a`, and generic `pkill`/`killall`. Every container created by this platform or during testing MUST carry labels `perfbench=true` and `perfbench.run=<run_id>` and a name prefixed `perfbench-<run_id>-`; remove only containers matching your own run ID.
- **No identifiers in tracked files.** Never commit GCP project IDs, bucket names, service account emails, hostnames, credentials, or workstation absolute paths. Use `.env` (git-ignored) for local settings.
- **No fixed local ports.** Bind ephemeral free ports on `127.0.0.1` for local runs, tests, and site previews.
- **No GitHub writes without approval.** Never run `git push` or mutating `gh` commands unless the owner asks.
- **Facts, not memory.** Look up versions, image tags/digests, action versions, and prices at their official sources. Never invent benchmark numbers, prices, or results.

---

## Fairness Rules

Code and manifests must enforce these—not merely document them:

- Every candidate gets a **fresh process/container** for every unit (with page-cache drop on GCP).
- All units of a trial run on the **same `sut` machine instance**; Spot preemption replaces all hosts in a new epoch and restarts the interrupted trial cleanly.
- Candidate execution order rotates left between trials.
- Identical CPU limits, memory limits, file-descriptor limit (`1,048,576`), host sysctl tuning, load driver, and network path apply to every candidate.
- During measurement, nothing else of the benchmark runs on `sut` except `node_exporter`, `cgroup_exporter`, and the idle `sut` agent (5 s poll, zero subprocesses).
- Every scenario request must pass `conformance` before load starts; every `parity` row in `benchmark.yaml` must match the actual code.
- Local `--local` runs validate plumbing only—their numbers are never published.

---

## Verify Before Saying Done

Run the checks relevant to what you changed and report exact commands, results, and what was **not** verified (matching `specs/PLATFORM.md` section 17):

1. `pytest -q -m "not container"` — fast suite passes.
2. `./bench validate --all` — zero `FAIL` rows.
3. `./bench report --check` — zero stale derived artifacts.
4. `./bench site --out _site` — site builds cleanly without touching tracked files.
5. `terraform fmt -check -recursive helpers/infra/` and `terraform init -backend=false && validate` on `helpers/infra/vm-pair` and `helpers/infra/vm-tier` (whenever Terraform changed).
6. `cargo test --locked` and `cargo clippy --all-targets --locked -- -D warnings` in `helpers/load/ramp-http` (whenever the Rust driver changed).
7. `./run_benchmark.sh <slug> --local` (whenever benchmarks, agents, drivers, telemetry, or runner lifecycle changed), confirming zero leftover `perfbench` containers afterward.
8. Inspect `git status` and `git diff` for stray files, local artifacts, or leaked identifiers.

---

## Commit Hygiene

- Keep commits few, focused, and logically grouped with conventional subjects (`feat(<area>): ...`, `fix(<area>): ...`, `docs(<area>): ...`).
- **Result commits are created by the runner, not by hand.** On a clean full GCP run (without `--no-commit`), `./run_benchmark.sh` creates `results(<slug>): register <run_id>` staging strictly the new `benchmarks/<slug>/results/<run_id>/`, `latest.json`, `results/index.json`, `benchmarks/<slug>/README.md`, and `README.md`.
- Never commit `.bench_work/`, `_site/`, `.env`, virtual environments, or local/synthetic benchmark numbers as real results.
