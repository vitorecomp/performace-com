# Rust (Actix Web) vs Zig (zzz): HTTP server — Run `20261204-053047-06c7d62`

> How do Rust (Actix Web) and Zig (zzz) compare on sustained HTTP/1.1 throughput within a 100 ms p99 latency SLO, tail latency, CPU, and memory under a stepped closed-loop client ramp on a 4-vCPU GCP SUT?

- **Benchmark:** `rust-vs-zig-http`
- **Run ID:** `20261204-053047-06c7d62` (started `2026-12-04T05:33:03Z`, finished `2026-12-04T05:58:49Z`)
- **Commit:** `06c7d629085f` (dirty: `no`)
- **Environment:** `gcp` · region `us-central1` · zone `us-central1-a` · provisioning `spot` · epochs `1` · preemptions `0`
- **Trials:** `1` (single trial — measures no run-to-run variation)
- **Load model:** closed-loop stepped ramp (`clients` wait `think_time_ms` between responses; not an open-loop arrival rate)

## Warnings & Validity

- **Run valid:** `yes`
- **Plaintext (Rust · Actix Web, Zig · zzz)** — `cpu_throttled`: SUT cgroup experienced CPU throttling during the run.
- **JSON (Rust · Actix Web, Zig · zzz)** — `cpu_throttled`: SUT cgroup experienced CPU throttling during the run.

## Scenario: Plaintext (`plaintext`)

GET /hello over HTTP/1.1 keep-alive; expects 200 text/plain with exact 13-byte body 'Hello, world!'.

**Driver:** `ramp-http` (closed-loop stepped ramp) · **Think time:** 10.0 ms · **SLO:** p99 <= 100.0 ms, error rate <= 0.10%

**Conclusive:** **Rust · Actix Web** was faster by **18.4%** on `max_rps_within_slo` (rust-actix leads zig-zzz by 18.4% (>= 10% threshold; 1 trial measures no run-to-run variation).).

| Candidate | Max RPS (SLO) | Peak RPS | p50 / p99 / p99.9 ms (SLO) | Error Rate | CPU (SLO / Max) | Mem MB (Idle / Max) | RPS / vCPU | $/1M req (OD / Spot) | Startup | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Rust · Actix Web | 413,800 | 413,800 | 2.00 / 61.57 / 85.31 | 0.000% | 96.4% / 99.8% | 5.6 / 198.9 | 103,450 | $0.0001 / $0.0001 | 692 ms | cpu_throttled |
| Zig · zzz | 349,436 | 349,436 | 1.64 / 46.17 / 53.25 | 0.000% | 100.0% / 100.0% | 10.4 / 190.9 | 87,359 | $0.0002 / $0.0001 | 563 ms | cpu_throttled |

### Plaintext — Charts

![Plaintext Throughput](charts/plaintext-rps.svg)

![Plaintext Latency](charts/plaintext-latency.svg)

![Plaintext SUT CPU](charts/plaintext-cpu.svg)

![Plaintext SUT Memory](charts/plaintext-memory.svg)

### Plaintext — Stage Breakdown

#### Rust · Actix Web

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 500 | 50,000 | 46,886 | 0.000% | 0.58 | 0.96 | 0.98 | 1.00 | 13.8% | 4.7% | 17.0 | yes | no |
| 2 | 1,000 | 100,100 | 93,831 | 0.000% | 0.59 | 0.96 | 0.99 | 1.02 | 25.6% | 9.5% | 29.7 | yes | no |
| 3 | 1,500 | 150,165 | 140,638 | 0.000% | 0.61 | 0.96 | 1.00 | 1.06 | 34.5% | 14.1% | 41.6 | yes | no |
| 4 | 2,000 | 200,180 | 187,289 | 0.000% | 0.64 | 0.96 | 1.03 | 1.21 | 36.2% | 19.3% | 53.4 | yes | no |
| 5 | 2,500 | 250,401 | 233,521 | 0.000% | 0.69 | 1.02 | 1.25 | 2.17 | 44.9% | 23.7% | 65.7 | yes | no |
| 6 | 3,000 | 300,360 | 278,390 | 0.000% | 0.75 | 1.25 | 1.65 | 3.56 | 55.7% | 27.8% | 78.0 | yes | no |
| 7 | 3,500 | 350,561 | 315,695 | 0.000% | 0.79 | 2.75 | 3.50 | 5.39 | 64.8% | 30.6% | 90.3 | yes | no |
| 8 | 4,000 | 400,360 | 338,618 | 0.000% | 0.83 | 6.38 | 7.28 | 8.38 | 71.9% | 32.0% | 101.9 | yes | no |
| 9 | 4,500 | 450,450 | 344,813 | 0.000% | 0.86 | 10.88 | 12.44 | 14.06 | 79.3% | 32.2% | 114.3 | yes | no |
| 10 | 5,000 | 500,601 | 355,324 | 0.000% | 0.86 | 15.13 | 16.48 | 17.81 | 83.4% | 32.5% | 126.5 | yes | no |
| 11 | 5,500 | 550,551 | 370,161 | 0.000% | 0.86 | 19.54 | 20.86 | 21.90 | 84.8% | 34.4% | 138.8 | yes | no |
| 12 | 6,000 | 600,240 | 380,490 | 0.000% | 0.86 | 26.29 | 28.61 | 31.73 | 88.5% | 34.8% | 150.8 | yes | no |
| 13 | 6,500 | 650,520 | 394,242 | 0.000% | 0.86 | 33.79 | 38.78 | 43.58 | 92.9% | 35.4% | 162.8 | yes | no |
| 14 | 7,000 | 700,701 | 403,696 | 0.000% | 0.89 | 44.06 | 48.64 | 56.58 | 97.2% | 35.7% | 174.9 | yes | no |
| 15 | 7,500 | 750,300 | 408,487 | 0.000% | 1.22 | 52.70 | 57.09 | 62.11 | 99.8% | 35.8% | 186.8 | yes | no |
| 16 | 8,000 | 800,320 | 413,800 | 0.000% | 2.00 | 55.87 | 61.57 | 85.31 | 96.4% | 34.7% | 198.8 | yes | no |

#### Zig · zzz

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 500 | 49,995 | 46,914 | 0.000% | 0.58 | 0.95 | 0.98 | 1.00 | 16.8% | 5.0% | 21.5 | yes | no |
| 2 | 1,000 | 100,100 | 93,859 | 0.000% | 0.59 | 0.95 | 0.98 | 1.02 | 31.2% | 11.1% | 33.5 | yes | no |
| 3 | 1,500 | 150,165 | 140,694 | 0.000% | 0.61 | 0.95 | 0.99 | 1.07 | 49.8% | 15.4% | 45.3 | yes | no |
| 4 | 2,000 | 200,180 | 187,106 | 0.000% | 0.66 | 0.97 | 1.08 | 1.44 | 71.5% | 18.4% | 57.0 | yes | no |
| 5 | 2,500 | 250,401 | 232,502 | 0.000% | 0.75 | 1.17 | 1.55 | 3.10 | 84.3% | 22.4% | 68.6 | yes | no |
| 6 | 3,000 | 300,360 | 275,040 | 0.000% | 0.79 | 1.68 | 2.83 | 5.62 | 90.9% | 26.8% | 80.2 | yes | no |
| 7 | 3,500 | 350,561 | 298,724 | 0.000% | 0.86 | 5.38 | 6.42 | 7.57 | 92.8% | 29.0% | 91.8 | yes | no |
| 8 | 4,000 | 400,400 | 308,890 | 0.000% | 0.90 | 8.73 | 9.80 | 11.33 | 95.3% | 29.3% | 102.4 | yes | no |
| 9 | 4,500 | 450,450 | 319,458 | 0.000% | 0.88 | 14.13 | 16.07 | 17.95 | 97.7% | 30.1% | 113.8 | yes | no |
| 10 | 5,000 | 500,551 | 326,676 | 0.000% | 0.89 | 21.12 | 25.70 | 33.50 | 99.2% | 30.4% | 125.2 | yes | no |
| 11 | 5,500 | 550,551 | 343,229 | 0.000% | 0.98 | 28.19 | 37.89 | 51.07 | 99.8% | 31.9% | 136.3 | yes | no |
| 12 | 6,000 | 600,360 | 349,436 | 0.000% | 1.64 | 34.85 | 46.17 | 53.25 | 100.0% | 32.6% | 147.3 | yes | no |
| 13 | 6,500 | 650,390 | 336,601 | 0.000% | 3.26 | 38.85 | 50.85 | 60.54 | 99.9% | 29.9% | 157.1 | yes | no |
| 14 | 7,000 | 700,420 | 324,106 | 0.000% | 4.65 | 50.27 | 59.23 | 64.99 | 99.9% | 30.1% | 167.7 | yes | no |
| 15 | 7,500 | 750,450 | 289,709 | 0.002% | 6.68 | 63.58 | 73.92 | 80.58 | 99.9% | 28.3% | 177.3 | yes | no |
| 16 | 8,000 | 800,641 | 314,555 | 0.002% | 6.97 | 60.06 | 68.03 | 76.03 | 96.2% | 28.8% | 187.5 | yes | no |

## Scenario: JSON (`json`)

GET /json over HTTP/1.1 keep-alive; expects 200 application/json serialized per request with exact 52-byte body '{"message":"Hello, world!","status":"ok","code":200}'.

**Driver:** `ramp-http` (closed-loop stepped ramp) · **Think time:** 10.0 ms · **SLO:** p99 <= 100.0 ms, error rate <= 0.10%

**Conclusive:** **Rust · Actix Web** was faster by **19.6%** on `max_rps_within_slo` (rust-actix leads zig-zzz by 19.6% (>= 10% threshold; 1 trial measures no run-to-run variation).).

| Candidate | Max RPS (SLO) | Peak RPS | p50 / p99 / p99.9 ms (SLO) | Error Rate | CPU (SLO / Max) | Mem MB (Idle / Max) | RPS / vCPU | $/1M req (OD / Spot) | Startup | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Rust · Actix Web | 399,889 | 399,889 | 1.35 / 65.38 / 79.30 | 0.000% | 99.8% / 99.8% | 5.5 / 198.8 | 99,972 | $0.0001 / $0.0001 | 554 ms | cpu_throttled |
| Zig · zzz | 334,308 | 334,308 | 1.03 / 42.94 / 52.09 | 0.000% | 99.6% / 99.9% | 10.4 / 226.5 | 83,577 | $0.0002 / $0.0001 | 548 ms | cpu_throttled |

### JSON — Charts

![JSON Throughput](charts/json-rps.svg)

![JSON Latency](charts/json-latency.svg)

![JSON SUT CPU](charts/json-cpu.svg)

![JSON SUT Memory](charts/json-memory.svg)

### JSON — Stage Breakdown

#### Rust · Actix Web

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 500 | 50,000 | 46,915 | 0.000% | 0.58 | 0.96 | 0.98 | 1.00 | 14.7% | 5.4% | 17.2 | yes | no |
| 2 | 1,000 | 100,100 | 93,883 | 0.000% | 0.59 | 0.95 | 0.98 | 1.02 | 27.6% | 10.5% | 29.6 | yes | no |
| 3 | 1,500 | 150,165 | 140,612 | 0.000% | 0.62 | 0.96 | 1.00 | 1.08 | 41.3% | 14.9% | 41.7 | yes | no |
| 4 | 2,000 | 200,180 | 187,109 | 0.000% | 0.66 | 0.97 | 1.06 | 1.25 | 56.0% | 18.7% | 53.4 | yes | no |
| 5 | 2,500 | 250,401 | 233,039 | 0.000% | 0.73 | 1.07 | 1.30 | 2.29 | 69.8% | 22.9% | 65.7 | yes | no |
| 6 | 3,000 | 300,360 | 277,711 | 0.000% | 0.77 | 1.27 | 1.69 | 3.76 | 78.9% | 28.5% | 78.2 | yes | no |
| 7 | 3,500 | 350,561 | 310,751 | 0.000% | 0.81 | 3.35 | 4.09 | 6.67 | 86.0% | 32.9% | 90.2 | yes | no |
| 8 | 4,000 | 400,360 | 332,472 | 0.000% | 0.92 | 7.02 | 7.95 | 9.06 | 88.4% | 36.0% | 101.9 | yes | no |
| 9 | 4,500 | 450,496 | 343,549 | 0.000% | 0.86 | 10.76 | 11.86 | 13.28 | 92.2% | 36.9% | 114.3 | yes | no |
| 10 | 5,000 | 500,501 | 357,200 | 0.000% | 0.88 | 14.87 | 16.46 | 18.00 | 95.0% | 36.1% | 126.4 | yes | no |
| 11 | 5,500 | 550,495 | 338,345 | 0.000% | 0.86 | 30.45 | 39.52 | 50.81 | 97.8% | 34.1% | 138.6 | yes | no |
| 12 | 6,000 | 600,360 | 367,204 | 0.000% | 0.86 | 31.77 | 41.02 | 45.12 | 97.9% | 37.7% | 150.5 | yes | no |
| 13 | 6,500 | 650,325 | 379,482 | 0.000% | 0.87 | 41.34 | 52.35 | 63.13 | 98.4% | 40.2% | 162.7 | yes | no |
| 14 | 7,000 | 700,701 | 394,695 | 0.000% | 0.98 | 49.25 | 59.01 | 68.03 | 99.7% | 38.6% | 174.8 | yes | no |
| 15 | 7,500 | 750,450 | 399,889 | 0.000% | 1.35 | 57.53 | 65.38 | 79.30 | 99.8% | 37.9% | 186.9 | yes | no |
| 16 | 8,000 | 800,480 | 390,738 | 0.000% | 2.31 | 64.13 | 77.95 | 85.25 | 95.9% | 36.4% | 198.8 | yes | no |

#### Zig · zzz

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 500 | 49,995 | 46,916 | 0.000% | 0.58 | 0.96 | 0.98 | 1.01 | 17.8% | 4.8% | 23.9 | yes | no |
| 2 | 1,000 | 100,100 | 93,928 | 0.000% | 0.59 | 0.85 | 0.98 | 1.02 | 36.5% | 9.0% | 38.1 | yes | no |
| 3 | 1,500 | 150,165 | 140,718 | 0.000% | 0.61 | 0.95 | 1.00 | 1.10 | 52.1% | 13.5% | 52.0 | yes | no |
| 4 | 2,000 | 200,180 | 187,057 | 0.000% | 0.66 | 0.97 | 1.11 | 1.76 | 60.8% | 18.8% | 66.0 | yes | no |
| 5 | 2,500 | 250,401 | 231,041 | 0.000% | 0.76 | 1.46 | 2.31 | 4.28 | 73.9% | 24.6% | 80.2 | yes | no |
| 6 | 3,000 | 300,360 | 266,073 | 0.000% | 0.81 | 3.56 | 5.16 | 8.24 | 82.7% | 27.7% | 93.8 | yes | no |
| 7 | 3,500 | 350,561 | 281,823 | 0.000% | 0.95 | 7.67 | 10.38 | 16.53 | 87.0% | 29.1% | 107.7 | yes | no |
| 8 | 4,000 | 400,400 | 298,480 | 0.000% | 0.87 | 10.59 | 12.38 | 14.95 | 91.0% | 30.7% | 120.9 | yes | no |
| 9 | 4,500 | 450,496 | 310,221 | 0.000% | 0.86 | 15.65 | 17.49 | 19.38 | 94.5% | 31.4% | 134.9 | yes | no |
| 10 | 5,000 | 500,651 | 323,836 | 0.000% | 0.88 | 21.87 | 24.89 | 29.60 | 97.5% | 32.6% | 148.5 | yes | no |
| 11 | 5,500 | 550,661 | 334,308 | 0.000% | 1.03 | 30.34 | 42.94 | 52.09 | 99.6% | 32.7% | 161.0 | yes | no |
| 12 | 6,000 | 600,420 | 332,314 | 0.000% | 2.21 | 35.36 | 45.79 | 55.23 | 99.9% | 31.9% | 174.2 | yes | no |
| 13 | 6,500 | 650,455 | 313,657 | 0.000% | 3.83 | 46.98 | 53.66 | 62.30 | 99.9% | 29.6% | 186.1 | yes | no |
| 14 | 7,000 | 700,420 | 322,205 | 0.000% | 4.82 | 44.45 | 54.37 | 60.70 | 99.9% | 30.3% | 199.8 | yes | no |
| 15 | 7,500 | 750,450 | 301,491 | 0.000% | 6.48 | 58.37 | 67.07 | 72.19 | 99.9% | 29.4% | 211.7 | yes | no |
| 16 | 8,000 | 800,400 | 317,032 | 0.001% | 7.18 | 54.88 | 61.60 | 70.78 | 96.3% | 30.0% | 225.6 | yes | no |

## Environment & Cost

| Role | Machine Type | vCPUs | Memory MB | Arch | CPU Model | Kernel | OS | Runtime |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| sut | c4-standard-4 | 4 | 14976 | amd64 | INTEL(R) XEON(R) PLATINUM 8581C CPU @ 2.30GHz | 7.0.0-1018-gcp | Ubuntu 24.04.5 LTS | Docker version 29.1.3, build 29.1.3-0ubuntu3~24.04.2 |
| loadgen | c4-standard-16 | 16 | 60260 | amd64 | INTEL(R) XEON(R) PLATINUM 8581C CPU @ 2.30GHz | 7.0.0-1018-gcp | Ubuntu 24.04.5 LTS | Docker version 29.1.3, build 29.1.3-0ubuntu3~24.04.2 |

- **Pricing snapshot:** `helpers/infra/pricing/gcp-2026-12-04.json` (`us-central1`, USD)
- **SUT hourly rate:** On-Demand `$0.1977/hr` · Spot `$0.1183/hr`
- **Estimated run compute cost:** `$0.2537` (compute list price, disks and network not included)

## Candidates

| Candidate | Language | Framework | Tuning | Image Size | Build Time |
| --- | --- | --- | --- | --- | --- |
| Rust · Actix Web | Rust 1.100.1 | actix-web 4.20.0 | backlog=8192, build=release, opt-level=3, lto=fat, codegen-units=1, panic=abort, strip=symbols, io_backend=epoll (tokio/mio), keep_alive=os, max_connections=16384 per worker, workers=4 | 10.3 MB | 82.5 s |
| Zig · zzz | Zig 0.17.1 | zzz 0.3.3 | allocator=std.heap.smp_allocator, backlog=8192 (per-worker SO_REUSEPORT), build=ReleaseFast, strip=true, io_backend=epoll (tardy), max_connection_count=4096 per worker (16384 total, static pool), max_keepalive_count=unlimited, socket_buffer_size=2KiB, stack_size=64KiB, workers=4 | 9.3 MB | 176.1 s |

## Parity Matrix

| Aspect | Rust · Actix Web | Zig · zzz |
| --- | --- | --- |
| Build optimisation | cargo build --release --locked (opt-level=3, lto=fat, codegen-units=1, panic=abort, strip=symbols) | zig build -Doptimize=ReleaseFast (strip=true) |
| Worker threads | 4, one per vCPU (read from WORKERS env var) | 4, one per vCPU (read from WORKERS env var) |
| CPU and memory limit | 4 CPUs, 8192 MB, RLIMIT_NOFILE 1048576 | 4 CPUs, 8192 MB, RLIMIT_NOFILE 1048576 |
| Requests and responses | identical HTTP/1.1 keep-alive requests; byte-identical 13-byte /hello and 52-byte per-request serialized /json bodies; no request logging | identical HTTP/1.1 keep-alive requests; byte-identical 13-byte /hello and 52-byte per-request serialized /json bodies; no request logging |
| Non-default settings | backlog=8192 (default 1024), max_connections=16384/worker (default 25000), keep_alive=KeepAlive::Os (default 5s) | Tardy(.epoll) (default .auto/io_uring blocked by container seccomp), per-worker SO_REUSEPORT sockets with backlog=8192 (default 4096), pooling=.static with size_tasks_initial=4160 and max_connection_count=4096/worker (16384 total), socket_buffer_size=2KiB (default 1MiB), stack_size=64KiB (default 1MiB), log_level=.err, std.heap.smp_allocator |
| Linux I/O multiplexing | epoll (Actix Web via Tokio/mio; zzz via Tardy(.epoll)) | epoll (Actix Web via Tokio/mio; zzz via Tardy(.epoll)) |
| Runtime container image | gcr.io/distroless/cc-debian12:nonroot (non-root user nonroot) | gcr.io/distroless/cc-debian12:nonroot (non-root user nonroot) |

## How to Reproduce

```bash
git checkout 06c7d629085fa581e30a3d35dce778acb7a5e897
./bench validate rust-vs-zig-http
./run_benchmark.sh rust-vs-zig-http --local          # local smoke verification
./run_benchmark.sh rust-vs-zig-http --trials 1       # cloud run on GCP
```
