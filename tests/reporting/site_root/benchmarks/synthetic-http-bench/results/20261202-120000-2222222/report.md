# [SYNTHETIC] HTTP Echo & JSON Server Comparison — Run `20261202-120000-2222222`

> [SYNTHETIC] Which synthetic HTTP candidate sustains higher closed-loop RPS within a 100 ms p99 SLO?

- **Benchmark:** `synthetic-http-bench`
- **Run ID:** `20261202-120000-2222222` (started `2026-12-02T12:00:00Z`, finished `2026-12-02T12:05:00Z`)
- **Commit:** `222222200000` (dirty: `no`)
- **Environment:** `gcp` · region `us-central1` · zone `us-central1-a` · provisioning `spot` · epochs `1` · preemptions `0`
- **Trials:** `1` (single trial — measures no run-to-run variation)
- **Load model:** closed-loop stepped ramp (`clients` wait `think_time_ms` between responses; not an open-loop arrival rate)

## Scenario: Plaintext (Synthetic) (`plaintext`)

Synthetic GET /hello returning a 13-byte text/plain payload.

**Driver:** `ramp-http` (closed-loop stepped ramp) · **Think time:** 10 ms · **SLO:** p99 <= 100 ms, error rate <= 0.10%

**Conclusive:** **Synth Beta (Alt)** was faster by **20.3%** on `max_rps_within_slo` (Margin 20.3% >= 10% single-trial threshold.). Single trial (1 trial): measures no run-to-run variation.

| Candidate | Max RPS (SLO) | Peak RPS | p50 / p99 / p99.9 ms (SLO) | Error Rate | CPU (SLO / Max) | Mem MB (Idle / Max) | RPS / vCPU | $/1M req (OD / Spot) | Startup | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Synth Alpha (Ref) | 59,000 | 59,000 | 15.80 / 65.85 / 102.07 | 0.040% | 94.0% / 94.0% | 28.0 / 48.0 | 14,750 | $0.0010 / $0.0003 | 145 ms | OK |
| Synth Beta (Alt) | 71,000 | 71,000 | 13.43 / 55.97 / 86.75 | 0.040% | 94.0% / 94.0% | 18.0 / 36.0 | 17,750 | $0.0008 / $0.0003 | 42 ms | OK |

### Plaintext (Synthetic) — Charts

![Plaintext (Synthetic) Throughput](charts/plaintext-rps.svg)

![Plaintext (Synthetic) Latency](charts/plaintext-latency.svg)

![Plaintext (Synthetic) SUT CPU](charts/plaintext-cpu.svg)

![Plaintext (Synthetic) SUT Memory](charts/plaintext-memory.svg)

### Plaintext (Synthetic) — Stage Breakdown

#### Synth Alpha (Ref)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 31,072 | 0.000% | 3.85 | 11.88 | 16.05 | 24.88 | 60.9% | 21.3% | 36.3 | yes | no |
| 2 | 500 | 50,000 | 40,784 | 0.000% | 4.25 | 13.10 | 17.70 | 27.43 | 72.4% | 27.7% | 38.7 | yes | no |
| 3 | 1,000 | 100,000 | 49,123 | 0.000% | 4.64 | 14.32 | 19.35 | 29.99 | 82.3% | 34.0% | 41.0 | yes | no |
| 4 | 2,000 | 200,000 | 55,523 | 0.000% | 5.04 | 15.54 | 21.00 | 32.55 | 89.9% | 40.3% | 43.3 | yes | no |
| 5 | 3,500 | 350,000 | 59,000 | 0.040% | 15.80 | 48.73 | 65.85 | 102.07 | 94.0% | 46.7% | 45.7 | yes | no |
| 6 | 5,000 | 500,000 | 57,230 | 0.040% | 16.20 | 49.95 | 67.50 | 104.62 | 91.9% | 53.0% | 48.0 | yes | no |

#### Synth Beta (Alt)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 37,392 | 0.000% | 3.27 | 10.09 | 13.64 | 21.14 | 60.9% | 21.3% | 24.3 | yes | no |
| 2 | 500 | 50,000 | 49,079 | 0.000% | 3.61 | 11.13 | 15.04 | 23.31 | 72.4% | 27.7% | 26.7 | yes | no |
| 3 | 1,000 | 100,000 | 59,115 | 0.000% | 3.95 | 12.17 | 16.45 | 25.50 | 82.3% | 34.0% | 29.0 | yes | no |
| 4 | 2,000 | 200,000 | 66,815 | 0.000% | 4.28 | 13.21 | 17.85 | 27.67 | 89.9% | 40.3% | 31.3 | yes | no |
| 5 | 3,500 | 350,000 | 71,000 | 0.040% | 13.43 | 41.42 | 55.97 | 86.75 | 94.0% | 46.7% | 33.7 | yes | no |
| 6 | 5,000 | 500,000 | 68,870 | 0.040% | 13.77 | 42.45 | 57.37 | 88.92 | 91.9% | 53.0% | 36.0 | yes | no |

## Scenario: JSON Serialization (Synthetic) (`json`)

Synthetic GET /json serializing a small JSON object per request.

**Driver:** `ramp-http` (closed-loop stepped ramp) · **Think time:** 10 ms · **SLO:** p99 <= 100 ms, error rate <= 0.10%

**Conclusive:** **Synth Beta (Alt)** was faster by **19.5%** on `max_rps_within_slo` (Margin 19.5% >= 10% threshold.). Single trial (1 trial): measures no run-to-run variation.

| Candidate | Max RPS (SLO) | Peak RPS | p50 / p99 / p99.9 ms (SLO) | Error Rate | CPU (SLO / Max) | Mem MB (Idle / Max) | RPS / vCPU | $/1M req (OD / Spot) | Startup | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Synth Alpha (Ref) | 41,000 | 41,000 | 21.07 / 87.80 / 136.09 | 0.040% | 94.0% / 94.0% | 29.0 / 48.0 | 10,250 | $0.0014 / $0.0004 | 145 ms | OK |
| Synth Beta (Alt) | 49,000 | 49,000 | 17.91 / 74.63 / 115.68 | 0.040% | 94.0% / 94.0% | 19.0 / 36.0 | 12,250 | $0.0012 / $0.0004 | 42 ms | OK |

### JSON Serialization (Synthetic) — Charts

![JSON Serialization (Synthetic) Throughput](charts/json-rps.svg)

![JSON Serialization (Synthetic) Latency](charts/json-latency.svg)

![JSON Serialization (Synthetic) SUT CPU](charts/json-cpu.svg)

![JSON Serialization (Synthetic) SUT Memory](charts/json-memory.svg)

### JSON Serialization (Synthetic) — Stage Breakdown

#### Synth Alpha (Ref)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 21,592 | 0.000% | 5.14 | 15.84 | 21.40 | 33.17 | 60.9% | 21.3% | 36.3 | yes | no |
| 2 | 500 | 50,000 | 28,341 | 0.000% | 5.66 | 17.46 | 23.60 | 36.58 | 72.4% | 27.7% | 38.7 | yes | no |
| 3 | 1,000 | 100,000 | 34,137 | 0.000% | 6.19 | 19.09 | 25.80 | 39.99 | 82.3% | 34.0% | 41.0 | yes | no |
| 4 | 2,000 | 200,000 | 38,584 | 0.000% | 6.72 | 20.72 | 28.00 | 43.40 | 89.9% | 40.3% | 43.3 | yes | no |
| 5 | 3,500 | 350,000 | 41,000 | 0.040% | 21.07 | 64.97 | 87.80 | 136.09 | 94.0% | 46.7% | 45.7 | yes | no |
| 6 | 5,000 | 500,000 | 39,770 | 0.040% | 21.60 | 66.60 | 90.00 | 139.50 | 91.9% | 53.0% | 48.0 | yes | no |

#### Synth Beta (Alt)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 25,806 | 0.000% | 4.37 | 13.46 | 18.19 | 28.19 | 60.9% | 21.3% | 24.3 | yes | no |
| 2 | 500 | 50,000 | 33,871 | 0.000% | 4.81 | 14.84 | 20.06 | 31.09 | 72.4% | 27.7% | 26.7 | yes | no |
| 3 | 1,000 | 100,000 | 40,797 | 0.000% | 5.26 | 16.23 | 21.93 | 33.99 | 82.3% | 34.0% | 29.0 | yes | no |
| 4 | 2,000 | 200,000 | 46,112 | 0.000% | 5.71 | 17.61 | 23.80 | 36.89 | 89.9% | 40.3% | 31.3 | yes | no |
| 5 | 3,500 | 350,000 | 49,000 | 0.040% | 17.91 | 55.23 | 74.63 | 115.68 | 94.0% | 46.7% | 33.7 | yes | no |
| 6 | 5,000 | 500,000 | 47,530 | 0.040% | 18.36 | 56.61 | 76.50 | 118.58 | 91.9% | 53.0% | 36.0 | yes | no |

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
git checkout 2222222000000000000000000000000000000000
./bench validate synthetic-http-bench
./run_benchmark.sh synthetic-http-bench --local          # local smoke verification
./run_benchmark.sh synthetic-http-bench --trials 1       # cloud run on GCP
```
