# Rust (Actix Web) vs Zig (zzz): HTTP server

Compares two compiled HTTP/1.1 servers — **Rust (`actix-web`)** and **Zig (`zzz`)** — on an identical 4-vCPU Google Cloud SUT (`c4-standard-4`) driven by a 16-vCPU closed-loop load generator (`c4-standard-16`) across `plaintext` (`GET /hello`) and `json` (`GET /json`) stepped client ramps.

Inspired by Anton Putra's *Zig vs Rust Performance Benchmark 2026* (`https://youtu.be/F8p4L3MFuEs`, `antonputra/tutorials` lesson 278).

Full design, pinned versions, parity matrix, and build log: [specs/rust-vs-zig-http.md](../../specs/rust-vs-zig-http.md).

## Results

<!-- perfbench:begin results -->
Latest registered run: [`20261204-114957-419ca1b`](results/20261204-114957-419ca1b/report.md) · `gcp` `us-central1` (`spot`) · `3` trials

### Plaintext

**Conclusive:** **Rust · Actix Web** was faster by **19.8%** on `max_rps_within_slo` (rust-actix leads zig-zzz by 19.8% (non-overlapping min/max across 3 trials).).

| Candidate | Max RPS (SLO) | Peak RPS | p99 (SLO) | Error Rate | CPU (SLO) | Mem Max |
| --- | --- | --- | --- | --- | --- | --- |
| Rust · Actix Web | 493,854 | 493,854 | 56.51 ms | 0.000% | 99.8% | 294.8 MB |
| Zig · zzz | 412,089 | 412,089 | 25.25 ms | 0.003% | 99.3% | 288.0 MB |

![Plaintext RPS](results/20261204-114957-419ca1b/charts/plaintext-rps.svg)

![Plaintext Latency](results/20261204-114957-419ca1b/charts/plaintext-latency.svg)

### JSON

**Conclusive:** **Rust · Actix Web** was faster by **18.4%** on `max_rps_within_slo` (rust-actix leads zig-zzz by 18.4% (non-overlapping min/max across 3 trials).).

| Candidate | Max RPS (SLO) | Peak RPS | p99 (SLO) | Error Rate | CPU (SLO) | Mem Max |
| --- | --- | --- | --- | --- | --- | --- |
| Rust · Actix Web | 476,692 | 476,692 | 60.99 ms | 0.000% | 99.8% | 295.4 MB |
| Zig · zzz | 402,523 | 402,523 | 27.07 ms | 0.003% | 99.5% | 342.2 MB |

![JSON RPS](results/20261204-114957-419ca1b/charts/json-rps.svg)

![JSON Latency](results/20261204-114957-419ca1b/charts/json-latency.svg)

### Registered Runs

| Run ID | Started | Trials | Valid | Warnings |
| --- | --- | --- | --- | --- |
| [`20261204-114957-419ca1b`](results/20261204-114957-419ca1b/report.md) | 2026-12-04T16:05:06Z | 3 | yes | 1 |
| [`20261204-053047-06c7d62`](results/20261204-053047-06c7d62/report.md) | 2026-12-04T05:33:03Z | 1 | yes | 1 |
<!-- perfbench:end results -->

## How to run

```bash
# Validate manifest, scenarios, parity, Dockerfiles, and spec
./bench validate rust-vs-zig-http

# Local smoke check (never registered or published)
./run_benchmark.sh rust-vs-zig-http --local

# Full GCP cloud run (provisions ephemeral Spot VMs, runs, always destroys, records results)
./run_benchmark.sh rust-vs-zig-http
```
