# [SYNTHETIC] HTTP Echo & JSON Server Comparison — Run `20261201-090000-1111111`

> [SYNTHETIC] Which synthetic HTTP candidate sustains higher closed-loop RPS within a 100 ms p99 SLO?

- **Benchmark:** `synthetic-http-bench`
- **Run ID:** `20261201-090000-1111111` (started `2026-12-01T09:00:00Z`, finished `2026-12-01T09:05:00Z`)
- **Commit:** `111111100000` (dirty: `no`)
- **Environment:** `gcp` · region `us-central1` · zone `us-central1-a` · provisioning `spot` · epochs `1` · preemptions `0`
- **Trials:** `1` (single trial — measures no run-to-run variation)
- **Load model:** closed-loop stepped ramp (`clients` wait `think_time_ms` between responses; not an open-loop arrival rate)

## Warnings & Validity

- **Run valid:** `no`
- **JSON Serialization (Synthetic) (Synth Alpha (Ref), Synth Beta (Alt))** — `errors_above_slo`: Error rate exceeded the configured SLO.
- **JSON Serialization (Synthetic) (Synth Alpha (Ref), Synth Beta (Alt))** — `loadgen_cpu_high`: Load generator CPU exceeded 75% in at least one stage.

## Scenario: Plaintext (Synthetic) (`plaintext`)

Synthetic GET /hello returning a 13-byte text/plain payload.

**Driver:** `ramp-http` (closed-loop stepped ramp) · **Think time:** 10 ms · **SLO:** p99 <= 100 ms, error rate <= 0.10%

**Conclusive:** **Synth Beta (Alt)** was faster by **21.8%** on `max_rps_within_slo` (Margin 21.8% >= 10% single-trial threshold.). Single trial (1 trial): measures no run-to-run variation.

| Candidate | Max RPS (SLO) | Peak RPS | p50 / p99 / p99.9 ms (SLO) | Error Rate | CPU (SLO / Max) | Mem MB (Idle / Max) | RPS / vCPU | $/1M req (OD / Spot) | Startup | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Synth Alpha (Ref) | 55,000 | 55,000 | 15.80 / 65.85 / 102.07 | 0.040% | 94.0% / 94.0% | 28.0 / 48.0 | 13,750 | $0.0011 / $0.0003 | 145 ms | OK |
| Synth Beta (Alt) | 67,000 | 67,000 | 13.43 / 55.97 / 86.75 | 0.040% | 94.0% / 94.0% | 18.0 / 36.0 | 16,750 | $0.0009 / $0.0003 | 42 ms | OK |

### Plaintext (Synthetic) — Charts

![Plaintext (Synthetic) Throughput](charts/plaintext-rps.svg)

![Plaintext (Synthetic) Latency](charts/plaintext-latency.svg)

![Plaintext (Synthetic) SUT CPU](charts/plaintext-cpu.svg)

![Plaintext (Synthetic) SUT Memory](charts/plaintext-memory.svg)

### Plaintext (Synthetic) — Stage Breakdown

#### Synth Alpha (Ref)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 28,965 | 0.000% | 3.85 | 11.88 | 16.05 | 24.88 | 60.9% | 21.3% | 36.3 | yes | no |
| 2 | 500 | 50,000 | 38,019 | 0.000% | 4.25 | 13.10 | 17.70 | 27.43 | 72.4% | 27.7% | 38.7 | yes | no |
| 3 | 1,000 | 100,000 | 45,793 | 0.000% | 4.64 | 14.32 | 19.35 | 29.99 | 82.3% | 34.0% | 41.0 | yes | no |
| 4 | 2,000 | 200,000 | 51,758 | 0.000% | 5.04 | 15.54 | 21.00 | 32.55 | 89.9% | 40.3% | 43.3 | yes | no |
| 5 | 3,500 | 350,000 | 55,000 | 0.040% | 15.80 | 48.73 | 65.85 | 102.07 | 94.0% | 46.7% | 45.7 | yes | no |
| 6 | 5,000 | 500,000 | 53,350 | 0.040% | 16.20 | 49.95 | 67.50 | 104.62 | 91.9% | 53.0% | 48.0 | yes | no |

#### Synth Beta (Alt)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 35,285 | 0.000% | 3.27 | 10.09 | 13.64 | 21.14 | 60.9% | 21.3% | 24.3 | yes | no |
| 2 | 500 | 50,000 | 46,314 | 0.000% | 3.61 | 11.13 | 15.04 | 23.31 | 72.4% | 27.7% | 26.7 | yes | no |
| 3 | 1,000 | 100,000 | 55,784 | 0.000% | 3.95 | 12.17 | 16.45 | 25.50 | 82.3% | 34.0% | 29.0 | yes | no |
| 4 | 2,000 | 200,000 | 63,051 | 0.000% | 4.28 | 13.21 | 17.85 | 27.67 | 89.9% | 40.3% | 31.3 | yes | no |
| 5 | 3,500 | 350,000 | 67,000 | 0.040% | 13.43 | 41.42 | 55.97 | 86.75 | 94.0% | 46.7% | 33.7 | yes | no |
| 6 | 5,000 | 500,000 | 64,990 | 0.040% | 13.77 | 42.45 | 57.37 | 88.92 | 91.9% | 53.0% | 36.0 | yes | no |

## Scenario: JSON Serialization (Synthetic) (`json`)

Synthetic GET /json serializing a small JSON object per request.

**Driver:** `ramp-http` (closed-loop stepped ramp) · **Think time:** 10 ms · **SLO:** p99 <= 100 ms, error rate <= 0.10%

**Inconclusive:** Trial ranges overlap / margin 3.8% below threshold. Single trial (1 trial): measures no run-to-run variation.

| Candidate | Max RPS (SLO) | Peak RPS | p50 / p99 / p99.9 ms (SLO) | Error Rate | CPU (SLO / Max) | Mem MB (Idle / Max) | RPS / vCPU | $/1M req (OD / Spot) | Startup | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Synth Alpha (Ref) | 37,830 | 39,000 | 21.60 / 90.00 / 139.50 | 0.420% | 91.9% / 94.0% | 29.0 / 48.0 | 9,458 | $0.0016 / $0.0005 | 145 ms | errors_above_slo, loadgen_cpu_high |
| Synth Beta (Alt) | 39,285 | 40,500 | 18.36 / 76.50 / 118.58 | 0.420% | 91.9% / 94.0% | 19.0 / 36.0 | 9,821 | $0.0015 / $0.0004 | 42 ms | errors_above_slo, loadgen_cpu_high |

### JSON Serialization (Synthetic) — Charts

![JSON Serialization (Synthetic) Throughput](charts/json-rps.svg)

![JSON Serialization (Synthetic) Latency](charts/json-latency.svg)

![JSON Serialization (Synthetic) SUT CPU](charts/json-cpu.svg)

![JSON Serialization (Synthetic) SUT Memory](charts/json-memory.svg)

### JSON Serialization (Synthetic) — Stage Breakdown

#### Synth Alpha (Ref)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 20,539 | 0.000% | 5.14 | 15.84 | 21.40 | 33.17 | 60.9% | 21.3% | 36.3 | yes | no |
| 2 | 500 | 50,000 | 26,959 | 0.000% | 5.66 | 17.46 | 23.60 | 36.58 | 72.4% | 27.7% | 38.7 | yes | no |
| 3 | 1,000 | 100,000 | 32,471 | 0.000% | 6.19 | 19.09 | 25.80 | 39.99 | 82.3% | 34.0% | 41.0 | yes | no |
| 4 | 2,000 | 200,000 | 36,701 | 0.420% | 6.72 | 20.72 | 28.00 | 43.40 | 89.9% | 40.3% | 43.3 | no | no |
| 5 | 3,500 | 350,000 | 39,000 | 0.040% | 21.07 | 64.97 | 87.80 | 136.09 | 94.0% | 82.4% | 45.7 | yes | YES |
| 6 | 5,000 | 500,000 | 37,830 | 0.040% | 21.60 | 66.60 | 90.00 | 139.50 | 91.9% | 53.0% | 48.0 | yes | no |

#### Synth Beta (Alt)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 21,329 | 0.000% | 4.37 | 13.46 | 18.19 | 28.19 | 60.9% | 21.3% | 24.3 | yes | no |
| 2 | 500 | 50,000 | 27,996 | 0.000% | 4.81 | 14.84 | 20.06 | 31.09 | 72.4% | 27.7% | 26.7 | yes | no |
| 3 | 1,000 | 100,000 | 33,720 | 0.000% | 5.26 | 16.23 | 21.93 | 33.99 | 82.3% | 34.0% | 29.0 | yes | no |
| 4 | 2,000 | 200,000 | 38,113 | 0.420% | 5.71 | 17.61 | 23.80 | 36.89 | 89.9% | 40.3% | 31.3 | no | no |
| 5 | 3,500 | 350,000 | 40,500 | 0.040% | 17.91 | 55.23 | 74.63 | 115.68 | 94.0% | 82.4% | 33.7 | yes | YES |
| 6 | 5,000 | 500,000 | 39,285 | 0.040% | 18.36 | 56.61 | 76.50 | 118.58 | 91.9% | 53.0% | 36.0 | yes | no |

## Environment & Cost

| Role | Machine Type | vCPUs | Memory MB | Arch | CPU Model | Kernel | OS | Runtime |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| sut | c4-standard-4 | 4 | 15360 | amd64 | Synthetic Emerald Rapids (fixture) | 6.8.0-synthetic | Ubuntu 24.04 LTS (synthetic fixture) | podman 5.8 (synthetic) |
| loadgen | c4-standard-16 | 16 | 61440 | amd64 | Synthetic Emerald Rapids (fixture) | 6.8.0-synthetic | Ubuntu 24.04 LTS (synthetic fixture) | podman 5.8 (synthetic) |

- **Pricing snapshot:** `helpers/infra/pricing/gcp-synthetic-fixture.json` (`us-central1`, USD)
- **SUT hourly rate:** On-Demand `$0.2120/hr` · Spot `$0.0640/hr`
- **Estimated run compute cost:** `$0.0160` (synthetic fixture rates (not real GCP billing))

## Candidates

| Candidate | Language | Framework | Tuning | Image Size | Build Time |
| --- | --- | --- | --- | --- | --- |
| Synth Alpha (Ref) | Rust synthetic-1.0 | alpha-http 0.1-synthetic | build=synthetic-release, workers=4 | 24.5 MB | 18.4 s |
| Synth Beta (Alt) | Zig synthetic-0.1 | beta-http 0.1-synthetic | build=synthetic-ReleaseFast, workers=4 | 11.2 MB | 9.2 s |

## Parity Matrix

| Aspect | Synth Alpha (Ref) | Synth Beta (Alt) |
| --- | --- | --- |
| Build optimisation | synthetic release | synthetic ReleaseFast |
| Worker threads | 4, one per vCPU (synthetic) | 4, one per vCPU (synthetic) |
| CPU and memory limit | 4 CPUs, 8192 MB (synthetic) | 4 CPUs, 8192 MB (synthetic) |
| Requests and responses | byte-identical synthetic payloads | byte-identical synthetic payloads |
| Non-default settings | none (synthetic default) | none (synthetic default) |

## How to Reproduce

```bash
git checkout 1111111000000000000000000000000000000000
./bench validate synthetic-http-bench
./run_benchmark.sh synthetic-http-bench --local          # local smoke verification
./run_benchmark.sh synthetic-http-bench --trials 1       # cloud run on GCP
```
