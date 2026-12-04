# Rust (Actix Web) vs Zig (zzz): HTTP server

Compares two compiled HTTP/1.1 servers — **Rust (`actix-web`)** and **Zig (`zzz`)** — on an identical 4-vCPU Google Cloud SUT (`c4-standard-4`) driven by a 16-vCPU closed-loop load generator (`c4-standard-16`) across `plaintext` (`GET /hello`) and `json` (`GET /json`) stepped client ramps.

Inspired by Anton Putra's *Zig vs Rust Performance Benchmark 2026* (`https://youtu.be/F8p4L3MFuEs`, `antonputra/tutorials` lesson 278).

Full design, pinned versions, parity matrix, and build log: [specs/rust-vs-zig-http.md](../../specs/rust-vs-zig-http.md).

## Results

<!-- perfbench:begin results -->
> **No registered cloud benchmark runs exist yet for `rust-vs-zig-http`.**
> Local smoke runs are never published as results. See [`specs/rust-vs-zig-http.md`](../../specs/rust-vs-zig-http.md) for the design and verification status.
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
