# Rust (Actix Web) vs Zig (zzz): HTTP server

Compares two compiled HTTP/1.1 servers — **Rust (`actix-web`)** and **Zig (`zzz`)** — on an identical 4-vCPU Google Cloud SUT (`c4-standard-4`) driven by a 16-vCPU closed-loop load generator (`c4-standard-16`) across `plaintext` (`GET /hello`) and `json` (`GET /json`) stepped client ramps.

Inspired by Anton Putra's *Zig vs Rust Performance Benchmark 2026* (`https://youtu.be/F8p4L3MFuEs`, `antonputra/tutorials` lesson 278).

Full design, pinned versions, parity matrix, and build log: [specs/rust-vs-zig-http.md](../../specs/rust-vs-zig-http.md).

## Results

<!-- perfbench:begin results -->
Latest registered run: [`20261204-053047-06c7d62`](results/20261204-053047-06c7d62/report.md) · `gcp` `us-central1` (`spot`) · `1` trial (single trial — measures no run-to-run variation)

### Plaintext

**Conclusive:** **Rust · Actix Web** was faster by **18.4%** on `max_rps_within_slo` (rust-actix leads zig-zzz by 18.4% (>= 10% threshold; 1 trial measures no run-to-run variation).).

| Candidate | Max RPS (SLO) | Peak RPS | p99 (SLO) | Error Rate | CPU (SLO) | Mem Max |
| --- | --- | --- | --- | --- | --- | --- |
| Rust · Actix Web | 413,800 | 413,800 | 61.57 ms | 0.000% | 96.4% | 198.9 MB |
| Zig · zzz | 349,436 | 349,436 | 46.17 ms | 0.000% | 100.0% | 190.9 MB |

![Plaintext RPS](results/20261204-053047-06c7d62/charts/plaintext-rps.svg)

![Plaintext Latency](results/20261204-053047-06c7d62/charts/plaintext-latency.svg)

### JSON

**Conclusive:** **Rust · Actix Web** was faster by **19.6%** on `max_rps_within_slo` (rust-actix leads zig-zzz by 19.6% (>= 10% threshold; 1 trial measures no run-to-run variation).).

| Candidate | Max RPS (SLO) | Peak RPS | p99 (SLO) | Error Rate | CPU (SLO) | Mem Max |
| --- | --- | --- | --- | --- | --- | --- |
| Rust · Actix Web | 399,889 | 399,889 | 65.38 ms | 0.000% | 99.8% | 198.8 MB |
| Zig · zzz | 334,308 | 334,308 | 42.94 ms | 0.000% | 99.6% | 226.5 MB |

![JSON RPS](results/20261204-053047-06c7d62/charts/json-rps.svg)

![JSON Latency](results/20261204-053047-06c7d62/charts/json-latency.svg)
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
