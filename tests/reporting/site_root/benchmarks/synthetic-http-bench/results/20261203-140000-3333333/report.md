# [SYNTHETIC] HTTP Echo & JSON Server Comparison — Run `20261203-140000-3333333`

> [SYNTHETIC] Which synthetic HTTP candidate sustains higher closed-loop RPS within a 100 ms p99 SLO?

- **Benchmark:** `synthetic-http-bench`
- **Run ID:** `20261203-140000-3333333` (started `2026-12-03T14:00:00Z`, finished `2026-12-03T14:12:00Z`)
- **Commit:** `333333300000` (dirty: `no`)
- **Environment:** `gcp` · region `us-central1` · zone `us-central1-a` · provisioning `spot` · epochs `1` · preemptions `0`
- **Trials:** `3` (3 trials, median reported)
- **Load model:** closed-loop stepped ramp (`clients` wait `think_time_ms` between responses; not an open-loop arrival rate)

## Warnings & Validity

- **Run valid:** `yes`
- **JSON Serialization (Synthetic) (Synth Alpha (Ref), Synth Beta (Alt))** — `not_saturated`: Ramp ended before the SUT reached saturation; throughput KPIs are lower bounds and must not be used to rank candidates.

## Scenario: Plaintext (Synthetic) (`plaintext`)

Synthetic GET /hello returning a 13-byte text/plain payload.

**Driver:** `ramp-http` (closed-loop stepped ramp) · **Think time:** 10 ms · **SLO:** p99 <= 100 ms, error rate <= 0.10%

**Conclusive:** **Synth Beta (Alt)** was faster by **20.2%** on `max_rps_within_slo` (Synth Beta's trial minimum exceeded Synth Alpha's maximum (20.2% median margin).). Median across 3 trials.

| Candidate | Max RPS (SLO) | Peak RPS | p50 / p99 / p99.9 ms (SLO) | Error Rate | CPU (SLO / Max) | Mem MB (Idle / Max) | RPS / vCPU | $/1M req (OD / Spot) | Startup | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Synth Alpha (Ref) | 62,000 (61,070–62,930) | 62,000 (61,070–62,930) | 15.80 / 65.85 / 102.07 | 0.040% | 94.0% / 94.0% | 28.0 / 48.0 | 15,500 | $0.0009 / $0.0003 | 145 ms | OK |
| Synth Beta (Alt) | 74,500 (73,382–75,618) | 74,500 (73,382–75,618) | 13.43 / 55.97 / 86.75 | 0.040% | 94.0% / 94.0% | 18.0 / 36.0 | 18,625 | $0.0008 / $0.0002 | 42 ms | OK |

### Plaintext (Synthetic) — Charts

![Plaintext (Synthetic) Throughput](charts/plaintext-rps.svg)

![Plaintext (Synthetic) Latency](charts/plaintext-latency.svg)

![Plaintext (Synthetic) SUT CPU](charts/plaintext-cpu.svg)

![Plaintext (Synthetic) SUT Memory](charts/plaintext-memory.svg)

### Plaintext (Synthetic) — Stage Breakdown

#### Synth Alpha (Ref)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 32,652 | 0.000% | 3.85 | 11.88 | 16.05 | 24.88 | 60.9% | 21.3% | 36.3 | yes | no |
| 2 | 500 | 50,000 | 42,858 | 0.000% | 4.25 | 13.10 | 17.70 | 27.43 | 72.4% | 27.7% | 38.7 | yes | no |
| 3 | 1,000 | 100,000 | 51,621 | 0.000% | 4.64 | 14.32 | 19.35 | 29.99 | 82.3% | 34.0% | 41.0 | yes | no |
| 4 | 2,000 | 200,000 | 58,346 | 0.000% | 5.04 | 15.54 | 21.00 | 32.55 | 89.9% | 40.3% | 43.3 | yes | no |
| 5 | 3,500 | 350,000 | 62,000 | 0.040% | 15.80 | 48.73 | 65.85 | 102.07 | 94.0% | 46.7% | 45.7 | yes | no |
| 6 | 5,000 | 500,000 | 60,140 | 0.040% | 16.20 | 49.95 | 67.50 | 104.62 | 91.9% | 53.0% | 48.0 | yes | no |

#### Synth Beta (Alt)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 39,235 | 0.000% | 3.27 | 10.09 | 13.64 | 21.14 | 60.9% | 21.3% | 24.3 | yes | no |
| 2 | 500 | 50,000 | 51,498 | 0.000% | 3.61 | 11.13 | 15.04 | 23.31 | 72.4% | 27.7% | 26.7 | yes | no |
| 3 | 1,000 | 100,000 | 62,029 | 0.000% | 3.95 | 12.17 | 16.45 | 25.50 | 82.3% | 34.0% | 29.0 | yes | no |
| 4 | 2,000 | 200,000 | 70,109 | 0.000% | 4.28 | 13.21 | 17.85 | 27.67 | 89.9% | 40.3% | 31.3 | yes | no |
| 5 | 3,500 | 350,000 | 74,500 | 0.040% | 13.43 | 41.42 | 55.97 | 86.75 | 94.0% | 46.7% | 33.7 | yes | no |
| 6 | 5,000 | 500,000 | 72,265 | 0.040% | 13.77 | 42.45 | 57.37 | 88.92 | 91.9% | 53.0% | 36.0 | yes | no |

## Scenario: JSON Serialization (Synthetic) (`json`)

Synthetic GET /json serializing a small JSON object per request.

**Driver:** `ramp-http` (closed-loop stepped ramp) · **Think time:** 10 ms · **SLO:** p99 <= 100 ms, error rate <= 0.10%

**Inconclusive:** Not saturated: ramp ended before candidates reached saturation. Median across 3 trials.

| Candidate | Max RPS (SLO) | Peak RPS | p50 / p99 / p99.9 ms (SLO) | Error Rate | CPU (SLO / Max) | Mem MB (Idle / Max) | RPS / vCPU | $/1M req (OD / Spot) | Startup | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Synth Alpha (Ref) | 44,000 (43,340–44,660) | 44,000 (43,340–44,660) | 7.25 / 30.20 / 46.81 | 0.000% | 94.0% / 94.0% | 29.0 / 48.0 | 11,000 | $0.0013 / $0.0004 | 145 ms | not_saturated |
| Synth Beta (Alt) | 45,800 (45,113–46,487) | 45,800 (45,113–46,487) | 6.16 / 25.67 / 39.79 | 0.000% | 94.0% / 94.0% | 19.0 / 36.0 | 11,450 | $0.0013 / $0.0004 | 42 ms | not_saturated |

### JSON Serialization (Synthetic) — Charts

![JSON Serialization (Synthetic) Throughput](charts/json-rps.svg)

![JSON Serialization (Synthetic) Latency](charts/json-latency.svg)

![JSON Serialization (Synthetic) SUT CPU](charts/json-cpu.svg)

![JSON Serialization (Synthetic) SUT Memory](charts/json-memory.svg)

### JSON Serialization (Synthetic) — Stage Breakdown

#### Synth Alpha (Ref)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 23,172 | 0.000% | 5.14 | 15.84 | 21.40 | 33.17 | 60.9% | 21.3% | 36.3 | yes | no |
| 2 | 500 | 50,000 | 30,415 | 0.000% | 5.66 | 17.46 | 23.60 | 36.58 | 72.4% | 27.7% | 38.7 | yes | no |
| 3 | 1,000 | 100,000 | 36,634 | 0.000% | 6.19 | 19.09 | 25.80 | 39.99 | 82.3% | 34.0% | 41.0 | yes | no |
| 4 | 2,000 | 200,000 | 41,407 | 0.000% | 6.72 | 20.72 | 28.00 | 43.40 | 89.9% | 40.3% | 43.3 | yes | no |
| 5 | 3,500 | 350,000 | 44,000 | 0.000% | 7.25 | 22.35 | 30.20 | 46.81 | 94.0% | 46.7% | 45.7 | yes | no |
| 6 | 5,000 | 500,000 | 44,000 | 0.000% | 7.78 | 23.98 | 32.40 | 50.22 | 94.0% | 53.0% | 48.0 | yes | no |

#### Synth Beta (Alt)

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 250 | 25,000 | 24,120 | 0.000% | 4.37 | 13.46 | 18.19 | 28.19 | 60.9% | 21.3% | 24.3 | yes | no |
| 2 | 500 | 50,000 | 31,659 | 0.000% | 4.81 | 14.84 | 20.06 | 31.09 | 72.4% | 27.7% | 26.7 | yes | no |
| 3 | 1,000 | 100,000 | 38,133 | 0.000% | 5.26 | 16.23 | 21.93 | 33.99 | 82.3% | 34.0% | 29.0 | yes | no |
| 4 | 2,000 | 200,000 | 43,101 | 0.000% | 5.71 | 17.61 | 23.80 | 36.89 | 89.9% | 40.3% | 31.3 | yes | no |
| 5 | 3,500 | 350,000 | 45,800 | 0.000% | 6.16 | 19.00 | 25.67 | 39.79 | 94.0% | 46.7% | 33.7 | yes | no |
| 6 | 5,000 | 500,000 | 45,800 | 0.000% | 6.61 | 20.38 | 27.54 | 42.69 | 94.0% | 53.0% | 36.0 | yes | no |

## Environment & Cost

| Role | Machine Type | vCPUs | Memory MB | Arch | CPU Model | Kernel | OS | Runtime |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| sut | c4-standard-4 | 4 | 15360 | amd64 | Synthetic Emerald Rapids (fixture) | 6.8.0-synthetic | Ubuntu 24.04 LTS (synthetic fixture) | podman 5.8 (synthetic) |
| loadgen | c4-standard-16 | 16 | 61440 | amd64 | Synthetic Emerald Rapids (fixture) | 6.8.0-synthetic | Ubuntu 24.04 LTS (synthetic fixture) | podman 5.8 (synthetic) |

- **Pricing snapshot:** `helpers/infra/pricing/gcp-synthetic-fixture.json` (`us-central1`, USD)
- **SUT hourly rate:** On-Demand `$0.2120/hr` · Spot `$0.0640/hr`
- **Estimated run compute cost:** `$0.0480` (synthetic fixture rates (not real GCP billing))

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
git checkout 3333333000000000000000000000000000000000
./bench validate synthetic-http-bench
./run_benchmark.sh synthetic-http-bench --local          # local smoke verification
./run_benchmark.sh synthetic-http-bench --trials 3       # cloud run on GCP
```
