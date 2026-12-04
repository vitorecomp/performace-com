# Benchmark Methodology

This page explains how `performace-com` runs benchmarks on Google Cloud, what the load generator actually measures, how every headline metric and verdict is computed, and where the limits of the method sit.

The binding technical specification lives in `specs/PLATFORM.md` in the repository.

## 1. What is measured and how

Every published benchmark compares two or more **candidates** (implementations) under the same **scenarios** (request workloads) inside a dedicated, freshly created Google Cloud VPC.

### Dedicated hosts and isolation

- **Standard topology (`vm-pair`)**: two private Compute Engine VMs in the same GCP zone with no external IP addresses and no inbound firewall rules from outside the VPC:
    - **`sut`** (system under test): runs one candidate at a time (default `c4-standard-4`, 4 vCPUs, 15 GB RAM).
    - **`loadgen`**: drives traffic, runs conformance checks, and scrapes telemetry (default `c4-standard-16`, 16 vCPUs, 60 GB RAM, sized well above the SUT so the client does not become the bottleneck).
- **Three-host topology (`vm-tier`)**: adds a dedicated **`dependency`** VM for shared backing services (such as a database or message broker), which is reset before every unit.
- **No Prometheus on the SUT**: Prometheus runs on `loadgen` and scrapes two lightweight exporters on `sut` every 2 seconds (`node_exporter` for host CPU and network, and a minimal on-demand cgroup v2 exporter for container/process memory, CPU, PIDs, and throttling). During measurement, nothing else of the benchmark runs on `sut` except the candidate, those two exporters, and the idle SUT agent polling once every 5 seconds. On GCP, host preparation applies identical sysctl/limit settings and stops `unattended-upgrades`, `apt-daily.timer`, and `apt-daily-upgrade.timer` (recording everything applied in `host_tuning`).

### Life of a unit

One **unit** is one candidate measured under one scenario in one trial. Every unit follows the same sequence:

1. **Fresh start**: No previous candidate is running. On GCP, the SUT host drops its Linux page cache. The candidate starts as a fresh container (or transient `systemd-run` unit in `native` mode) with the same CPU limit, memory limit, and file-descriptor limit (`1,048,576`) for every candidate. The SUT agent polls the readiness endpoint on `127.0.0.1` every 50 ms and records `startup_ms`.
2. **Conformance**: From `loadgen`, every conformance check in `benchmark.yaml` (HTTP status, exact body / JSON equality / SHA-256, and required response header prefixes) must pass before any measurement starts. A failure aborts the run so candidates doing different work are never compared.
3. **Idle sample**: `idle_sample_s` seconds with zero traffic to measure baseline memory.
4. **Load**: A warm-up stage (stage 0, excluded from stage KPIs) followed by stepped concurrency stages (stages `1..N`).
5. **Telemetry collection**: `loadgen` pulls raw, un-aggregated Prometheus counter and gauge samples (`host_raw.json`) rather than relying on PromQL `rate()`.
6. **Stop and cool-down**: The candidate is stopped and removed, exit code / OOM / restart metadata are recorded, outputs are uploaded to the run's GCS bus (`unit.json` written last), and the SUT rests for `cooldown_s` seconds before the next unit.

### Same-machine fairness and Spot preemptions

All units of a trial run sequentially on the **same `sut` VM instance** so candidates do not get compared across different physical hosts. Between trials (`--trials N`), candidate order rotates left so no candidate always goes first or last.

GCP runs default to Spot VMs. If a Spot VM is preempted mid-trial, the runner replaces **all** hosts in a new provisioning **epoch**, keeps any already-completed trials, and restarts the interrupted trial from its first unit. Partial outputs from the preempted epoch are discarded and never mixed into results.

## 2. The closed-loop load model (and what it does not show)

The built-in HTTP load driver, `ramp-http`, uses a **closed-loop** model (matching the stepped-client ramp style popularized by Anton Putra's HTTP server benchmarks):

- A **client** is one persistent HTTP/1.1 keep-alive connection that repeats a simple loop: send request -> read full response -> sleep `think_time_ms` (with seeded jitter `+/- think_time_jitter`) -> send next request. To avoid timer-granularity overshoot distorting offered load, `ramp-http` tracks per-client sleep overshoot (actual sleep minus target sleep—never server response latency) so mean actual think time at `10 ms` stays within `1%` of the target, and reports `think_time_ms_actual` per stage in `summary.json`.
- A **stage** holds a fixed number of such clients for `duration_s` seconds. When stepping up to a higher stage, new clients are added evenly during the stage's `settle_s` settle period.
- The first `settle_s` seconds of every stage are excluded from that stage's summary numbers; only the remaining `hold` window (`measured_s = duration_s - settle_s`) is scored.

### What this model shows

- While the server responds quickly, offered load is approximately `clients / think_time` (for example, `500` clients with a `10 ms` think time offer about `50,000 req/s`).
- As concurrency steps upward, you can see throughput climb, CPU and memory rise, tail latency inflect, and the point where the server stops scaling or violates its latency/error SLO.

### What this model does not show

- **It is not an open-loop (constant arrival rate) benchmark.** When a server slows down under load, each closed-loop client waits for its in-flight response before starting its think time and sending the next request. That naturally throttles the incoming request rate ("coordinated omission").
- Consequently, closed-loop tail latencies (`p99`, `p99.9`) reflect what a **fixed pool of concurrent clients** experiences, not the unbounded queue build-up a service would suffer if independent users kept arriving at a fixed rate during a stall.
- Results from `ramp-http` are explicitly labeled `"load_model": "closed-loop"` and should never be read as open-loop constant-arrival-rate measurements. Benchmarks that need other workload shapes can use the `k6` or `custom` drivers.

## 3. Metrics and KPIs in plain words

All time-series host metrics are computed from raw cumulative counters by linearly interpolating counter values against each exporter's read-time clock (`node_time_seconds` from `node_exporter` and `perfbench_sut_read_time_seconds` from `cgroup_exporter`, falling back to Prometheus scrape timestamps when absent) at the exact start and end timestamp of each driver bucket (with monotonic counter-reset unwrapping). For host CPU, when read timestamps are absent or the all-modes CPU rate differs from the machine's vCPU count by more than `3%`, percentages fall back to self-normalizing over all CPU modes (`busy / all_modes`, except on buckets with a counter reset). In GCP (`strict`) mode, missing host samples fail normalization rather than turning into silent zeros.

| Metric | Plain-English meaning |
|---|---|
| **`max_rps_within_slo`** *(headline KPI)* | Highest stage throughput (successful `ok` requests/second) among stages that **meet the SLO** and are **not load-generator-limited**. `null` if no stage meets the SLO. `slo_stage` names that stage. |
| **`peak_rps`** | Highest stage throughput (`ok` requests/second) among all non-load-generator-limited stages, even if latency or errors exceeded the SLO. `peak_stage` names that stage. |
| **`offered_rps`** | Target request rate of a stage: `clients / (think_time / 1000)` using the stage's measured `think_time_ms_actual` when present and `> 0`, falling back to the configured `think_time_ms` (`null` when `<= 0`). |
| **`rps`** | Successful (`ok`, HTTP 2xx) responses divided by `measured_s` (the stage's `hold` window, excluding `settle_s`). Error responses are never counted as throughput. |
| **`error_rate`** | Total errors (`timeout` + `connect` + `http_4xx` + `http_5xx` + `other`) divided by total requests in the measured `hold` window. |
| **`latency_ms`** (`p50`, `p90`, `p95`, `p99`, `p999`, `max`, `mean`) | End-to-end request time from starting to write the request to finishing reading the response, recorded in HDR histograms (1 microsecond resolution, 3 significant digits). Only successful (`ok`) responses enter the histogram so fast 4xx/5xx failures or timeouts cannot pull latency down. Each stage has its **own single histogram** across all measured requests in its `hold` window: percentiles are **never averaged** across intervals or trials, and percentiles are never taken over other percentiles. If a bucket or stage has zero successful responses, all latency fields are `null` and `meets_slo` is `false`. |
| **`meets_slo`** | True for a stage only when `p99` is present, `p99 <= slo.p99_ms`, and `error_rate <= slo.max_error_rate`. |
| **`loadgen_limited`** | True for a stage when mean `loadgen` host CPU exceeds `75%`. Load-generator-limited stages are disqualified from `peak_rps` and `max_rps_within_slo`. |
| **`sut_cpu_pct`** (`cpu_pct_at_slo`, `cpu_pct_at_peak`, `cpu_pct_max`) | Whole-host CPU utilization on the SUT machine (`0%` to `100%`, where `100%` means every vCPU is busy), counting all non-idle, non-iowait modes (`user`, `system`, `softirq`, `irq`, `steal`, `nice`). **Host CPU** is the headline CPU number because Linux kernel network processing (`softirq` / `system`) happens outside a container's own cgroup accounting. Container-only CPU (`sut_container_cpu_pct`) is recorded alongside it. |
| **`sut_mem_mb`** (`mem_mb_idle`, `mem_mb_at_slo`, `mem_mb_max`) | Candidate cgroup v2 working set (`memory.current - inactive_file`) in decimal megabytes (`1 MB = 1,000,000 bytes`), measured over the recorded idle window (`idle_started_ts` to `idle_finished_ts`), during `slo_stage`, and at peak across the unit. Anonymous memory (`rss`) is also recorded in time series. |
| **`rps_per_vcpu`** | `max_rps_within_slo` divided by the SUT machine's vCPU count. |
| **`startup_ms`** | Milliseconds from process/container start until the first passing readiness check on `127.0.0.1`. |
| **`usd_per_million_requests`** & **`_spot`** | Compute cost efficiency at `max_rps_within_slo`: `sut_usd_per_hour / (max_rps_within_slo * 3600) * 1,000,000` for on-demand and Spot list prices. `null` if `max_rps_within_slo` or pricing is unavailable. |

### Saturation and validity checks

Let **E** be the stages of a unit that are **not** `loadgen_limited`, in stage order. A unit is marked **`saturated: true`** when **E** is non-empty and at least one of three conditions holds:

1. **SLO inflection**: no stage in **E** meets the SLO, **or** the stage that achieved `max_rps_within_slo` is not the last stage of **E** (meaning throughput within SLO peaked before the end of the ramp);
2. **CPU ceiling**: some stage in **E** reaches `sut_cpu_pct >= 95%`;
3. **Throughput plateau**: taking `last` as the final stage of **E** and `ref` as the latest earlier stage of **E** with `clients <= 0.8 * clients(last)`, the final stage delivers less than a 5% throughput gain (`rps(last) < 1.05 * rps(ref)`).

If a unit never reaches saturation (for example, throughput grows linearly with steady latency all the way to the last stage), it carries the `not_saturated` warning: the ramp ended before the server hit its ceiling, so its throughput is only a lower bound and **must not be used to rank candidates**.

A unit is **`validity.ok: true`** only when conformance passed, zero OOM kills occurred, the SUT had zero restarts, and host telemetry is complete. All validity warnings are surfaced on reports and the site, scoped to the exact scenario and candidate they affect:

- `not_saturated` — candidate did not saturate during the ramp.
- `loadgen_cpu_high` — load generator CPU exceeded `75%` in at least one interval or stage.
- `errors_above_slo` — aggregate error rate over measured stages exceeded `slo.max_error_rate`.
- `cpu_throttled` — cgroup CPU throttling reached at least `1%` of the unit's measured time (`throttled_s` is always reported).
- `cpu_accounting_inconsistent` — a measured stage's all-modes host CPU rate differed from the machine's vCPU count by more than `3%`.
- `telemetry_incomplete` — one or more buckets lacked host telemetry samples.
- `sut_restarted` — candidate process restarted during the unit.
- `oom_killed` — candidate was terminated by the Linux OOM killer.

## 4. When a difference counts (verdicts)

Verdicts are computed independently per scenario on **`max_rps_within_slo`**. A report or site page only calls a candidate "faster" when the verdict is **conclusive**.

A verdict can be conclusive only if **every** candidate in the scenario:
1. is valid (`validity.ok == true`),
2. reached saturation (`validity.saturated == true`), and
3. met the SLO (`max_rps_within_slo` is non-null) in **every** trial.

When all three hold, candidates are ranked by `max_rps_within_slo` (median across trials) and `margin_pct = (leader - runner_up) / runner_up * 100`:

- **3 or more trials**: conclusive only if the leader's **minimum** `max_rps_within_slo` across trials is strictly greater than the runner-up's **maximum** (completely non-overlapping trial ranges).
- **1 or 2 trials**: conclusive only if `margin_pct >= 10%`.

Otherwise, `leader` is `null`, `conclusive` is `false`, and the verdict explains why in plain words.

## 5. What one trial means

By default, a run performs **1 trial** (`--trials 1`) to keep routine runs fast and inexpensive.

- **1 trial measures no run-to-run variation.** It cannot detect noisy-neighbor drift between runs, cannot compute a non-overlapping range, and requires at least a `10%` gap to call a leader. Every report from a 1-trial run states this explicitly.
- **Multi-trial runs (`--trials 3` or more)** rotate candidate order between trials, report the **lower median** for scalar KPIs, record min/max `spread` for `max_rps_within_slo` and `peak_rps`, and display the stage table, latency percentiles (`latency_ms_at_slo`, `latency_ms_at_peak`), and primary time series directly from the **median trial** (never averaged across trials).

## 6. Cost basis

Dollar metrics (`run_cost_estimate_usd`, `usd_per_million_requests`, `usd_per_million_requests_spot`) use dated JSON snapshots stored in `helpers/infra/pricing/gcp-<YYYY-MM-DD>.json`:

- Snapshots are captured directly from Google Cloud's public Compute Engine and Spot VM pricing pages via `./bench pricing update`, with source URLs and UTC capture timestamp recorded inside each file.
- **Basis**: `compute list price, disks and network not included` — VM vCPU/RAM hourly list rates in USD for the run's region (`us-central1` by default). Boot disks, Cloud NAT gateway/data charges, GCS operations, and sustained/committed-use discounts are excluded.
- If a machine type is missing from the snapshot, cost fields remain `null` with a warning; prices are never guessed.

## 7. Known limits

- **Closed-loop load generation**: As explained in Section 2, `ramp-http` paces each client after its previous response, so it does not model open-loop constant arrival rates under server stalls.
- **Single-trial default**: One trial shows one point-in-time measurement without run-to-run variance. Use `--trials 3` (or higher) before drawing tight conclusions.
- **Cloud environment variance**: Even when both candidates share the same SUT VM within a trial, cloud host load, Spot preemptions, and VM boot placement vary across days and zones. Always inspect `environment` metadata, `preemptions`, and `epochs`.
- **2-second host telemetry granularity and `/proc/stat` drift**: Host CPU, memory, and network are scraped every 2 seconds and interpolated to bucket boundaries; sub-second spikes are smoothed across the bucket width. Under heavy network softirq/idle transitions, Linux `/proc/stat` all-modes counters can drift slightly from wall-clock vCPU time; read-time counter timestamps, self-normalizing host CPU (`busy / all_modes`), and the `cpu_accounting_inconsistent` warning surface and mitigate this rather than hiding it.
- **Local runs are not benchmarks**: `./run_benchmark.sh <slug> --local` runs both agents and containers on one workstation under the short `smoke` profile and writes outputs (including a local-smoke-disclaimed `report.md` and `charts/*.svg`) strictly under git-ignored `.bench_work/runs/<run_id>/out/`. It proves correctness, conformance, and wiring only—local numbers are never registered in Git and never shown on the site.
- **Registration policy**: Only clean-tree, `full`-profile GCP runs are registered under `benchmarks/<slug>/results/<run_id>/`. `summary.json` and `timeseries.json` are immutable once committed; `report.md`, SVG charts, `results/index.json`, README tables, and the static site are deterministically regenerated from them.
