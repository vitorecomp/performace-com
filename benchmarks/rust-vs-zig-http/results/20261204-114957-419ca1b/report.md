# Rust (Actix Web) vs Zig (zzz): HTTP server — Run `20261204-114957-419ca1b`

> How do Rust (Actix Web) and Zig (zzz) compare on sustained HTTP/1.1 throughput within a 100 ms p99 latency SLO, tail latency, CPU, and memory under a stepped closed-loop client ramp on a 4-vCPU GCP SUT?

- **Benchmark:** `rust-vs-zig-http`
- **Run ID:** `20261204-114957-419ca1b` (started `2026-12-04T16:05:06Z`, finished `2026-12-04T17:09:15Z`)
- **Commit:** `419ca1b7c8a9` (dirty: `no`)
- **Environment:** `gcp` · region `us-central1` · zone `us-central1-a` · provisioning `spot` · epochs `1` · preemptions `0`
- **Trials:** `3` (3 trials, median reported)
- **Load model:** closed-loop stepped ramp (`clients` wait `think_time_ms` between responses; not an open-loop arrival rate)

## Warnings & Validity

- **Run valid:** `yes`
- **Plaintext (Rust · Actix Web, Zig · zzz)** — `cpu_accounting_inconsistent`: Host CPU all-modes rate differed from vCPU count by more than 3% in a measured stage; host CPU percentages fell back to self-normalization over all modes.
- **JSON (Rust · Actix Web, Zig · zzz)** — `cpu_accounting_inconsistent`: Host CPU all-modes rate differed from vCPU count by more than 3% in a measured stage; host CPU percentages fell back to self-normalization over all modes.

## Scenario: Plaintext (`plaintext`)

GET /hello over HTTP/1.1 keep-alive; expects 200 text/plain with exact 13-byte body 'Hello, world!'.

**Driver:** `ramp-http` (closed-loop stepped ramp) · **Think time:** 10.0 ms · **SLO:** p99 <= 100.0 ms, error rate <= 0.10%

**Conclusive:** **Rust · Actix Web** was faster by **19.8%** on `max_rps_within_slo` (rust-actix leads zig-zzz by 19.8% (non-overlapping min/max across 3 trials).).

| Candidate | Max RPS (SLO) | Peak RPS | p50 / p99 / p99.9 ms (SLO) | Error Rate | CPU (SLO / Max) | Mem MB (Idle / Max) | RPS / vCPU | $/1M req (OD / Spot) | Startup | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Rust · Actix Web | 493,854 (459,505–499,494) | 493,854 (462,559–499,494) | 1.50 / 56.51 / 62.59 | 0.000% | 99.8% / 99.8% | 5.3 / 294.8 | 123,464 | $0.0001 / $0.0001 | 543 ms | cpu_accounting_inconsistent |
| Zig · zzz | 412,089 (395,443–423,535) | 412,089 (395,443–423,535) | 1.07 / 25.25 / 31.68 | 0.003% | 99.3% / 100.0% | 16.6 / 288.0 | 103,022 | $0.0001 / $0.0001 | 551 ms | cpu_accounting_inconsistent |

### Plaintext — Charts

![Plaintext Throughput](charts/plaintext-rps.svg)

![Plaintext Latency](charts/plaintext-latency.svg)

![Plaintext SUT CPU](charts/plaintext-cpu.svg)

![Plaintext SUT Memory](charts/plaintext-memory.svg)

### Plaintext — Stage Breakdown

#### Rust · Actix Web

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 1,500 | 150,015 | 148,700 | 0.000% | 0.08 | 0.14 | 0.20 | 0.41 | 32.4% | 12.3% | 41.4 | yes | no |
| 2 | 2,200 | 220,198 | 217,849 | 0.000% | 0.09 | 0.21 | 0.30 | 0.42 | 41.4% | 17.7% | 58.0 | yes | no |
| 3 | 2,900 | 290,407 | 285,922 | 0.000% | 0.12 | 0.38 | 0.58 | 1.61 | 53.4% | 23.0% | 75.2 | yes | no |
| 4 | 3,600 | 360,541 | 350,859 | 0.000% | 0.16 | 0.82 | 1.24 | 2.54 | 65.2% | 28.4% | 92.1 | yes | no |
| 5 | 4,300 | 430,603 | 398,199 | 0.000% | 0.22 | 3.03 | 3.57 | 5.24 | 75.0% | 32.1% | 109.1 | yes | no |
| 6 | 5,000 | 500,851 | 425,450 | 0.000% | 0.28 | 6.58 | 7.46 | 8.56 | 80.3% | 34.2% | 125.8 | yes | no |
| 7 | 5,700 | 570,571 | 444,078 | 0.000% | 0.32 | 10.47 | 11.45 | 13.14 | 83.6% | 34.8% | 142.9 | yes | no |
| 8 | 6,400 | 640,512 | 459,983 | 0.000% | 0.37 | 15.64 | 17.10 | 19.93 | 87.8% | 35.9% | 160.1 | yes | no |
| 9 | 7,100 | 710,497 | 469,819 | 0.000% | 0.44 | 23.12 | 25.68 | 29.34 | 92.2% | 36.9% | 176.5 | yes | no |
| 10 | 7,800 | 780,468 | 486,995 | 0.000% | 0.56 | 31.44 | 35.52 | 40.73 | 95.3% | 38.4% | 193.2 | yes | no |
| 11 | 8,500 | 850,170 | 493,258 | 0.000% | 0.89 | 43.07 | 48.35 | 53.85 | 98.4% | 38.8% | 210.3 | yes | no |
| 12 | 9,200 | 920,276 | 493,854 | 0.000% | 1.50 | 50.14 | 56.51 | 62.59 | 99.8% | 38.1% | 227.4 | yes | no |
| 13 | 9,900 | 990,594 | 484,016 | 0.000% | 2.51 | 53.85 | 70.78 | 88.89 | 99.8% | 38.9% | 243.8 | yes | no |
| 14 | 10,600 | 1,060,636 | 479,341 | 0.000% | 3.46 | 64.32 | 72.83 | 85.63 | 99.8% | 39.9% | 261.0 | yes | no |
| 15 | 11,300 | 1,130,226 | 476,893 | 0.000% | 4.37 | 71.81 | 80.70 | 95.30 | 99.8% | 41.5% | 277.7 | yes | no |
| 16 | 12,000 | 1,199,880 | 461,496 | 0.000% | 5.49 | 86.59 | 102.33 | 120.83 | 96.6% | 36.8% | 294.6 | no | no |

#### Zig · zzz

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 1,500 | 150,015 | 148,245 | 0.000% | 0.09 | 0.27 | 0.36 | 0.49 | 35.1% | 13.4% | 51.5 | yes | no |
| 2 | 2,200 | 220,198 | 216,257 | 0.000% | 0.12 | 0.49 | 0.65 | 0.89 | 48.6% | 18.5% | 68.1 | yes | no |
| 3 | 2,900 | 290,407 | 281,463 | 0.000% | 0.17 | 0.90 | 1.24 | 2.43 | 60.9% | 24.9% | 84.3 | yes | no |
| 4 | 3,600 | 360,541 | 341,531 | 0.000% | 0.21 | 1.75 | 2.45 | 4.35 | 78.3% | 27.8% | 100.5 | yes | no |
| 5 | 4,300 | 430,646 | 369,269 | 0.000% | 0.26 | 5.65 | 6.77 | 8.56 | 87.7% | 30.5% | 116.9 | yes | no |
| 6 | 5,000 | 500,851 | 381,809 | 0.000% | 0.31 | 9.57 | 10.98 | 13.18 | 90.3% | 31.5% | 132.0 | yes | no |
| 7 | 5,700 | 570,628 | 391,616 | 0.000% | 0.40 | 17.42 | 23.92 | 41.44 | 95.0% | 33.1% | 147.1 | yes | no |
| 8 | 6,400 | 640,577 | 412,089 | 0.000% | 1.07 | 21.28 | 25.25 | 31.68 | 99.3% | 34.3% | 162.9 | yes | no |
| 9 | 7,100 | 710,640 | 401,339 | 0.000% | 2.65 | 27.82 | 33.82 | 48.06 | 99.9% | 33.6% | 177.3 | yes | no |
| 10 | 7,800 | 780,468 | 392,594 | 0.000% | 4.01 | 33.47 | 40.45 | 49.34 | 99.9% | 32.9% | 191.3 | yes | no |
| 11 | 8,500 | 850,340 | 366,964 | 0.002% | 5.79 | 51.68 | 63.58 | 73.28 | 100.0% | 33.7% | 206.6 | yes | no |
| 12 | 9,200 | 920,368 | 317,160 | 0.007% | 9.78 | 67.26 | 74.50 | 82.69 | 100.0% | 31.2% | 221.2 | yes | no |
| 13 | 9,900 | 990,198 | 303,647 | 0.010% | 13.27 | 67.45 | 74.94 | 80.96 | 99.9% | 30.1% | 238.9 | yes | no |
| 14 | 10,600 | 1,060,530 | 298,891 | 0.011% | 16.50 | 66.30 | 74.69 | 79.55 | 99.9% | 30.5% | 255.8 | yes | no |
| 15 | 11,300 | 1,130,339 | 280,850 | 0.017% | 21.65 | 68.80 | 77.31 | 82.05 | 100.0% | 29.9% | 267.5 | yes | no |
| 16 | 12,000 | 1,200,120 | 275,963 | 0.014% | 25.58 | 67.97 | 76.42 | 82.62 | 97.1% | 28.4% | 282.0 | yes | no |

## Scenario: JSON (`json`)

GET /json over HTTP/1.1 keep-alive; expects 200 application/json serialized per request with exact 52-byte body '{"message":"Hello, world!","status":"ok","code":200}'.

**Driver:** `ramp-http` (closed-loop stepped ramp) · **Think time:** 10.0 ms · **SLO:** p99 <= 100.0 ms, error rate <= 0.10%

**Conclusive:** **Rust · Actix Web** was faster by **18.4%** on `max_rps_within_slo` (rust-actix leads zig-zzz by 18.4% (non-overlapping min/max across 3 trials).).

| Candidate | Max RPS (SLO) | Peak RPS | p50 / p99 / p99.9 ms (SLO) | Error Rate | CPU (SLO / Max) | Mem MB (Idle / Max) | RPS / vCPU | $/1M req (OD / Spot) | Startup | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Rust · Actix Web | 476,692 (462,874–478,390) | 476,692 (462,874–478,390) | 2.91 / 60.99 / 74.69 | 0.000% | 99.8% / 99.9% | 5.5 / 295.4 | 119,173 | $0.0001 / $0.0001 | 547 ms | cpu_accounting_inconsistent |
| Zig · zzz | 402,523 (349,732–411,210) | 402,523 (349,732–411,210) | 1.17 / 27.07 / 30.85 | 0.003% | 99.5% / 100.0% | 16.5 / 342.2 | 100,631 | $0.0001 / $0.0001 | 550 ms | cpu_accounting_inconsistent |

### JSON — Charts

![JSON Throughput](charts/json-rps.svg)

![JSON Latency](charts/json-latency.svg)

![JSON SUT CPU](charts/json-cpu.svg)

![JSON SUT Memory](charts/json-memory.svg)

### JSON — Stage Breakdown

#### Rust · Actix Web

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 1,500 | 150,015 | 148,627 | 0.000% | 0.08 | 0.16 | 0.22 | 0.32 | 31.7% | 12.2% | 41.4 | yes | no |
| 2 | 2,200 | 220,198 | 217,547 | 0.000% | 0.10 | 0.26 | 0.39 | 0.62 | 46.5% | 17.7% | 58.6 | yes | no |
| 3 | 2,900 | 290,407 | 285,484 | 0.000% | 0.13 | 0.44 | 0.64 | 1.04 | 56.7% | 22.0% | 75.4 | yes | no |
| 4 | 3,600 | 360,541 | 349,129 | 0.000% | 0.18 | 1.03 | 1.42 | 3.11 | 68.7% | 27.4% | 92.7 | yes | no |
| 5 | 4,300 | 430,603 | 389,199 | 0.000% | 0.26 | 4.19 | 5.57 | 6.88 | 76.9% | 30.6% | 109.6 | yes | no |
| 6 | 5,000 | 500,851 | 405,751 | 0.000% | 0.29 | 8.62 | 9.75 | 11.21 | 82.4% | 31.7% | 126.5 | yes | no |
| 7 | 5,700 | 570,513 | 429,397 | 0.000% | 0.35 | 12.64 | 14.10 | 16.06 | 86.0% | 33.2% | 143.5 | yes | no |
| 8 | 6,400 | 640,577 | 451,041 | 0.000% | 0.41 | 17.17 | 18.11 | 19.49 | 90.0% | 35.0% | 160.3 | yes | no |
| 9 | 7,100 | 710,568 | 466,516 | 0.000% | 0.47 | 24.09 | 25.49 | 27.30 | 93.6% | 36.5% | 177.0 | yes | no |
| 10 | 7,800 | 780,468 | 475,870 | 0.000% | 0.68 | 32.93 | 40.51 | 47.42 | 97.3% | 37.8% | 194.1 | yes | no |
| 11 | 8,500 | 850,510 | 465,014 | 0.000% | 1.16 | 53.66 | 63.17 | 67.07 | 99.7% | 37.4% | 211.0 | yes | no |
| 12 | 9,200 | 920,552 | 472,411 | 0.000% | 2.06 | 51.49 | 65.18 | 72.51 | 99.7% | 38.4% | 228.1 | yes | no |
| 13 | 9,900 | 989,604 | 476,692 | 0.000% | 2.91 | 57.05 | 60.99 | 74.69 | 99.8% | 39.5% | 244.9 | yes | no |
| 14 | 10,600 | 1,059,576 | 469,756 | 0.000% | 3.94 | 63.39 | 69.38 | 72.77 | 99.8% | 39.8% | 261.8 | yes | no |
| 15 | 11,300 | 1,130,226 | 466,177 | 0.000% | 4.88 | 73.15 | 78.46 | 83.90 | 99.7% | 37.5% | 278.6 | yes | no |
| 16 | 12,000 | 1,200,961 | 469,086 | 0.000% | 5.72 | 78.02 | 83.97 | 97.60 | 97.4% | 36.0% | 295.4 | yes | no |

#### Zig · zzz

| Stage | Clients | Offered RPS | Measured RPS | Error Rate | p50 ms | p95 ms | p99 ms | p99.9 ms | SUT CPU | Loadgen CPU | Mem MB | SLO | LG Limited |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 1,500 | 150,000 | 148,229 | 0.000% | 0.09 | 0.28 | 0.36 | 0.47 | 36.4% | 12.3% | 58.4 | yes | no |
| 2 | 2,200 | 220,198 | 216,068 | 0.000% | 0.12 | 0.52 | 0.67 | 1.16 | 51.9% | 17.9% | 77.9 | yes | no |
| 3 | 2,900 | 290,407 | 279,633 | 0.000% | 0.20 | 1.14 | 1.52 | 2.78 | 67.4% | 21.9% | 97.4 | yes | no |
| 4 | 3,600 | 360,541 | 333,932 | 0.000% | 0.25 | 2.92 | 4.07 | 8.45 | 79.6% | 28.5% | 117.1 | yes | no |
| 5 | 4,300 | 430,689 | 352,592 | 0.000% | 0.34 | 7.00 | 8.18 | 9.93 | 84.4% | 32.2% | 135.8 | yes | no |
| 6 | 5,000 | 500,851 | 372,684 | 0.000% | 0.38 | 12.15 | 13.57 | 15.09 | 90.7% | 32.2% | 154.4 | yes | no |
| 7 | 5,700 | 570,628 | 392,450 | 0.000% | 0.48 | 16.96 | 18.18 | 19.58 | 95.4% | 32.4% | 172.6 | yes | no |
| 8 | 6,400 | 640,577 | 402,523 | 0.000% | 1.17 | 22.11 | 27.07 | 30.85 | 99.7% | 33.9% | 192.3 | yes | no |
| 9 | 7,100 | 710,711 | 380,548 | 0.000% | 3.13 | 28.82 | 34.62 | 43.26 | 99.9% | 31.8% | 209.9 | yes | no |
| 10 | 7,800 | 780,468 | 369,833 | 0.000% | 4.68 | 37.57 | 46.78 | 53.18 | 100.0% | 31.1% | 227.9 | yes | no |
| 11 | 8,500 | 850,510 | 375,231 | 0.002% | 6.13 | 39.52 | 47.13 | 50.78 | 100.0% | 31.4% | 244.9 | yes | no |
| 12 | 9,200 | 920,460 | 366,675 | 0.003% | 7.87 | 47.26 | 52.45 | 60.96 | 99.9% | 32.4% | 263.1 | yes | no |
| 13 | 9,900 | 990,099 | 355,949 | 0.004% | 9.46 | 50.69 | 56.29 | 61.38 | 99.9% | 34.6% | 281.3 | yes | no |
| 14 | 10,600 | 1,060,530 | 342,856 | 0.009% | 12.06 | 73.15 | 86.91 | 92.73 | 99.9% | 34.9% | 300.9 | yes | no |
| 15 | 11,300 | 1,130,452 | 325,277 | 0.010% | 15.07 | 84.22 | 92.61 | 95.23 | 99.9% | 31.8% | 320.1 | yes | no |
| 16 | 12,000 | 1,199,880 | 312,904 | 0.014% | 18.82 | 89.22 | 93.38 | 101.18 | 98.6% | 31.5% | 338.3 | yes | no |

## Environment & Cost

| Role | Machine Type | vCPUs | Memory MB | Arch | CPU Model | Kernel | OS | Runtime |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| sut | c4-standard-4 | 4 | 14976 | amd64 | INTEL(R) XEON(R) PLATINUM 8581C CPU @ 2.30GHz | 7.0.0-1018-gcp | Ubuntu 24.04.5 LTS | Docker version 29.1.3, build 29.1.3-0ubuntu3~24.04.2 |
| loadgen | c4-standard-16 | 16 | 60260 | amd64 | INTEL(R) XEON(R) PLATINUM 8581C CPU @ 2.30GHz | 7.0.0-1018-gcp | Ubuntu 24.04.5 LTS | Docker version 29.1.3, build 29.1.3-0ubuntu3~24.04.2 |

- **Pricing snapshot:** `helpers/infra/pricing/gcp-2026-12-04.json` (`us-central1`, USD)
- **SUT hourly rate:** On-Demand `$0.1977/hr` · Spot `$0.1183/hr`
- **Estimated run compute cost:** `$0.6321` (compute list price, disks and network not included)

## Candidates

| Candidate | Language | Framework | Tuning | Image Size | Build Time |
| --- | --- | --- | --- | --- | --- |
| Rust · Actix Web | Rust 1.100.1 | actix-web 4.20.0 | backlog=16384, build=release, opt-level=3, lto=fat, codegen-units=1, panic=abort, strip=symbols, io_backend=epoll (tokio/mio), keep_alive=os, max_connections=16384 per worker (65536 total), workers=4 | 10.3 MB | 87.5 s |
| Zig · zzz | Zig 0.17.1 | zzz 0.3.3 | allocator=std.heap.smp_allocator, backlog=16384 (per-worker SO_REUSEPORT), build=ReleaseFast, strip=true, io_backend=epoll (tardy), max_connection_count=8192 per worker (32768 total, static pool), max_keepalive_count=unlimited, socket_buffer_size=2KiB, stack_size=64KiB, workers=4 | 9.3 MB | 158.0 s |

## Parity Matrix

| Aspect | Rust · Actix Web | Zig · zzz |
| --- | --- | --- |
| Build optimisation | cargo build --release --locked (opt-level=3, lto=fat, codegen-units=1, panic=abort, strip=symbols) | zig build -Doptimize=ReleaseFast (strip=true) |
| Worker threads | 4, one per vCPU (read from WORKERS env var) | 4, one per vCPU (read from WORKERS env var) |
| CPU and memory limit | 4 CPUs, 8192 MB, RLIMIT_NOFILE 1048576 | 4 CPUs, 8192 MB, RLIMIT_NOFILE 1048576 |
| Requests and responses | identical HTTP/1.1 keep-alive requests; byte-identical 13-byte /hello and 52-byte per-request serialized /json bodies; no request logging | identical HTTP/1.1 keep-alive requests; byte-identical 13-byte /hello and 52-byte per-request serialized /json bodies; no request logging |
| Non-default settings | backlog=16384 (default 1024), max_connections=16384/worker (65536 total; default 25000/worker), keep_alive=KeepAlive::Os (default 5s) | Tardy(.epoll) (default .auto/io_uring blocked by container seccomp), per-worker SO_REUSEPORT sockets with backlog=16384 (default 4096), pooling=.static with size_tasks_initial=8256 and max_connection_count=8192/worker (32768 total), socket_buffer_size=2KiB (default 1MiB), stack_size=64KiB (default 1MiB), log_level=.err, std.heap.smp_allocator |
| Linux I/O multiplexing | epoll (Actix Web via Tokio/mio; zzz via Tardy(.epoll)) | epoll (Actix Web via Tokio/mio; zzz via Tardy(.epoll)) |
| Runtime container image | gcr.io/distroless/cc-debian12:nonroot (non-root user nonroot) | gcr.io/distroless/cc-debian12:nonroot (non-root user nonroot) |

## How to Reproduce

```bash
git checkout 419ca1b7c8a96805d01b553c62b0e2bca78021a8
./bench validate rust-vs-zig-http
./run_benchmark.sh rust-vs-zig-http --local          # local smoke verification
./run_benchmark.sh rust-vs-zig-http --trials 3       # cloud run on GCP
```
