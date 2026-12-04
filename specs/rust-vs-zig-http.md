# Rust (Actix Web) vs Zig (zzz): HTTP server

## Question

How do **Rust (`actix-web`)** and **Zig (`zzz`)** compare on sustained HTTP/1.1 throughput within a 100 ms p99 latency SLO, tail latency, host CPU utilization, and container memory footprint under a stepped closed-loop client ramp on an identical 4-vCPU Google Cloud SUT (`c4-standard-4`)?

Inspired by Anton Putra's *Zig vs Rust Performance Benchmark 2026* (`https://youtu.be/F8p4L3MFuEs`, `antonputra/tutorials` lesson 278). Out of scope: TLS termination, HTTP/2 or HTTP/3 multiplexing, database or network-backend I/O, compression middleware, and open-loop (constant arrival rate) latency under coordinated omission.

## Candidates

Both candidates are compiled into stripped release binaries and packaged into the same minimal non-root runtime image (`gcr.io/distroless/cc-debian12:nonroot`, UID `65532`), listening on TCP port `8080`, reading `WORKERS` from the environment (set to `4` on the 4-vCPU SUT), and disabling all per-request logging.

| Field | `rust-actix` | `zig-zzz` |
|---|---|---|
| Display name | Rust · Actix Web | Zig · zzz |
| Language & toolchain | Rust `1.100.1` (`rustc 1.100.1`, edition `2024`) | Zig `0.17.1` (official `x86_64-linux` tarball, SHA-256 verified) |
| Framework & lock | `actix-web` `4.20.0` (`serde` `1.0.229`, `serde_json` `1.0.154`, `tokio` `1.54.1` locked in `Cargo.lock`) | `tardy-org/zzz` `v0.3.3` (`56bae659fd69f1cbd4201fb552f5adae4c51fd9c`, hash `zzz-0.3.3-4HoaJlJUAgCw2_i0zpvhMo5T5Oz9KGjtNrmep0GjyXUM` in `build.zig.zon`) |
| Builder image | `docker.io/library/rust:1.100.1-slim-bookworm@sha256:7f55bdacb9854ccd96333fc949abd7a6d8b8eff9e0e50463b4980dd2b30eba57` | `docker.io/library/debian:bookworm-20261123-slim@sha256:311f7a192fd9a92b165a86b32fa3aae9005b11849bfb1db2d4fd784559ee464f` + Zig `0.17.1` (`sha256:3581863e3cbcfd0fce0efc682ce7e9e93da96668a977791d356a26d2a7e9b17a`) |
| Runtime image | `gcr.io/distroless/cc-debian12:nonroot@sha256:777e96cf322c46bc32aca926c263624c4dc8d7cf37e2fa65ba2c7e697318ebbb` | `gcr.io/distroless/cc-debian12:nonroot@sha256:777e96cf322c46bc32aca926c263624c4dc8d7cf37e2fa65ba2c7e697318ebbb` |
| Build flags | `cargo build --release --locked` (`opt-level=3`, `lto="fat"`, `codegen-units=1`, `panic="abort"`, `strip="symbols"`) | `zig build -Doptimize=ReleaseFast` (`strip=true`) |
| Runtime settings | `WORKERS=4`, `.backlog(8192)`, `.max_connections(16384)` per worker, `.keep_alive(KeepAlive::Os)`, Tokio/`mio` `epoll` | `WORKERS=4`, `Tardy(.epoll)`, per-worker `SO_REUSEPORT` sockets with `backlog=8192`, `pooling=.static`, `size_tasks_initial=4160`, `max_connection_count=4096`/worker (`16384` total), `max_keepalive_count=null`, `socket_buffer_size=2KiB`, `stack_size=64KiB`, `std.heap.smp_allocator`, `log_level=.err` |
| User & port | `nonroot:nonroot`, `0.0.0.0:8080` | `nonroot:nonroot`, `0.0.0.0:8080` |

### Version decisions relative to reference lesson 278

Reference lesson 278 (`antonputra/tutorials/lessons/278`, late 2025) pinned `actix-web` `4.12.1` (`serde` `1.0.228`, `serde_json` `1.0.149`) on Rust and a personal fork `bernardassan/zzz?ref=zig-0.15.2#0cdb4b7c33e3a2c74498915fb412b53586884ada` on Zig `0.15.2` (with a comment noting Zig `0.15.2` support was not yet merged upstream).

Checked on 2026-12-03 against upstream registries and GitHub:

- **Zig & `zzz`**: The `zig-0.15.2` branch in `bernardassan/zzz` no longer exists (`git ls-remote` lists only `main` and `zig-0.15.1`), breaking the lesson's `build.zig.zon` Git URL. Meanwhile, upstream `tardy-org/zzz` released official tag `v0.3.3` on 2026-10-28 targeting Zig `0.17.0+`, and Zig `0.17.1` (2026-11-02) is the latest stable Zig release (with `0.16.0` and `0.17.0` also released since `0.15.2`). We moved to official `tardy-org/zzz` `v0.3.3` on Zig `0.17.1` so the benchmark builds from an official tagged release rather than a deleted branch on a personal fork.
- **Rust & `actix-web`**: Latest stable Rust is `1.100.1` (2026-11-25) and latest stable `actix-web` is `4.20.0` (`serde` `1.0.229`, `serde_json` `1.0.154`, `tokio` `1.54.1`). We moved to Rust `1.100.1` and `actix-web` `4.20.0` so both candidates are evaluated on their current late-2026 stable releases while preserving the lesson's exact release profile (`opt-level=3`, `lto="fat"`, `codegen-units=1`, `panic="abort"`, `strip="symbols"`).

## Workload

Defined in `benchmarks/rust-vs-zig-http/workload/scenarios.yaml` using the `ramp-http` closed-loop HTTP/1.1 keep-alive driver:

- **Scenarios**:
  1. `plaintext`: `GET /hello` -> `200 OK`, `Content-Type` starting with `text/plain`, exact 13-byte body `Hello, world!` (SHA-256 `315f5bdb76d078c43b8ac0064e4a0164612b1fce77c869345bfc94c75894edd3`).
  2. `json`: `GET /json` -> `200 OK`, `Content-Type` starting with `application/json`, exact 52-byte compact JSON body `{"message":"Hello, world!","status":"ok","code":200}` (SHA-256 `2458ac016d4af17197311baf609c4ce77a016fdbea549ccc171f741a28fc6c3b`), serialized on every request via `actix_web::web::Json` (`serde_json`) in Rust and `std.json.Stringify.valueAlloc(ctx.arena, ...)` in Zig.
- **Full profile (provisional)**:
  - **Note**: The stage plan below is **provisional until the first GCP cloud run calibrates it** to verify both candidates reach saturation (`sut_cpu_pct.total >= 95%`, delivery `< 90%` of offered RPS, or SLO breach) while `loadgen` CPU remains `<= 75%`.
  - Think time: `10 ms` (`think_time_jitter: 0.1`), `request_timeout_ms: 1000`.
  - Idle sample: `5 s`; warm-up: `500` clients for `15 s`; cool-down: `20 s`.
  - Ramp: `500` to `8000` clients in `16` linear stages (`500` client increments: `500, 1000, ..., 8000`), `15 s` per stage (`settle_s: 3`, `interval_s: 2`, `12 s` measured hold per stage).
  - SLO: `p99 <= 100 ms` and `max_error_rate <= 0.001` (`0.1 %`).
- **Smoke profile**:
  - `interval_s: 1`, `settle_s: 1`, `idle_sample_s: 1`, `cooldown_s: 1`, warm-up `8` clients for `2 s`, ramp `8 -> 32` clients in `3` stages of `4 s` (`16 s` nominal per unit, well under the 30 s limit).

### Measured response headers and wire sizes (HTTP/1.1 keep-alive)

Verified locally with `curl --http1.1 -D -` and raw socket inspection against both built container images:

| Scenario | Candidate | Status line | Response headers (with `\r\n` size) | Headers only | Full head (incl. status & `\r\n`) | Body | Total wire response |
|---|---|---|---|---:|---:|---:|---:|
| `plaintext` (`/hello`) | `rust-actix` | `HTTP/1.1 200 OK` (17 B) | `content-length: 13` (20 B), `content-type: text/plain; charset=utf-8` (41 B), `date: <IMF-fixdate>` (37 B) | 98 B | 117 B | 13 B | 130 B |
| `plaintext` (`/hello`) | `zig-zzz` | `HTTP/1.1 200 OK` (17 B) | `Server: Zzz` (13 B), `Connection: keep-alive` (24 B), `Content-Type: text/plain` (26 B), `Content-Length: 13` (20 B) | 83 B | 102 B | 13 B | 115 B |
| `json` (`/json`) | `rust-actix` | `HTTP/1.1 200 OK` (17 B) | `content-length: 52` (20 B), `content-type: application/json` (32 B), `date: <IMF-fixdate>` (37 B) | 89 B | 108 B | 52 B | 160 B |
| `json` (`/json`) | `zig-zzz` | `HTTP/1.1 200 OK` (17 B) | `Server: Zzz` (13 B), `Connection: keep-alive` (24 B), `Content-Type: application/json` (32 B), `Content-Length: 52` (20 B) | 89 B | 108 B | 52 B | 160 B |

## Fairness

Every candidate executes as a fresh container per unit on the same SUT VM, with identical container limits, host tuning, load driver, and network path, rotating candidate order across trials. Conformance checks enforce exact status, `Content-Type` prefix, and byte-identical bodies before every unit's load phase begins.

| Parity ID | Aspect | `rust-actix` | `zig-zzz` |
|---|---|---|---|
| `build` | Build optimisation | `cargo build --release --locked` (`opt-level=3`, `lto=fat`, `codegen-units=1`, `panic=abort`, `strip=symbols`) | `zig build -Doptimize=ReleaseFast` (`strip=true`) |
| `concurrency` | Worker threads | 4, one per vCPU (read from `WORKERS` env var) | 4, one per vCPU (read from `WORKERS` env var) |
| `resources` | CPU and memory limit | 4 CPUs, 8192 MB, `RLIMIT_NOFILE` 1048576 | 4 CPUs, 8192 MB, `RLIMIT_NOFILE` 1048576 |
| `workload` | Requests and responses | Identical HTTP/1.1 keep-alive requests; byte-identical 13-byte `/hello` and 52-byte per-request serialized `/json` bodies; no request logging | Identical HTTP/1.1 keep-alive requests; byte-identical 13-byte `/hello` and 52-byte per-request serialized `/json` bodies; no request logging |
| `tuning` | Non-default settings | `backlog=8192` (default 1024), `max_connections=16384`/worker (default 25000), `keep_alive=KeepAlive::Os` (default 5 s) | `Tardy(.epoll)` (default `.auto`/`io_uring` blocked by container seccomp), per-worker `SO_REUSEPORT` sockets with `backlog=8192` (default 4096), `pooling=.static` with `size_tasks_initial=4160` and `max_connection_count=4096`/worker (16384 total), `socket_buffer_size=2KiB` (default 1 MiB), `stack_size=64KiB` (default 1 MiB), `log_level=.err`, `std.heap.smp_allocator` |
| `io_backend` | Linux I/O multiplexing | `epoll` (Actix Web via Tokio/`mio`) | `epoll` (`zzz` via `Tardy(.epoll)`) |
| `base_image` | Runtime container image | `gcr.io/distroless/cc-debian12:nonroot` (non-root user `nonroot`) | `gcr.io/distroless/cc-debian12:nonroot` (non-root user `nonroot`) |

### Unavoidable framework differences

- **Default response headers**: Actix Web emits an RFC 9110 `date` header (cached per second internally) and adds `; charset=utf-8` to `text/plain` on `/hello` (15 bytes larger on `/hello`; identical 108-byte head on `/json`). `zzz` emits `Server: Zzz` and `Connection: keep-alive` and omits `Date`. Both use their framework's standard response path without stripping or forging headers.
- **Connection memory model**: `zzz` requires static connection/task pools (`max_connection_count = 4096` per worker, `16384` total) to avoid pool reallocation bugs under high concurrency, which pre-allocates per-slot buffers at startup (reflected transparently in `mem_mb_idle`). Actix Web allocates connection state dynamically up to `max_connections = 16384` per worker.
- **Accept architecture**: Actix Web accepts connections via dedicated accept thread(s) and dispatches sockets to 4 worker threads; `zzz` runs 4 independent `epoll` workers, each bound to port `8080` with `SO_REUSEPORT` so the Linux kernel distributes connections directly across workers. Both run exactly 4 HTTP request-processing worker threads.

## Environment

- **Topology**: `vm-pair`, `amd64`.
- **GCP machine types**: SUT `c4-standard-4` (4 vCPU, 15 GB RAM), load generator `c4-standard-16` (16 vCPU, 60 GB RAM).
- **Default region & provisioning**: `us-central1`, Spot VMs by default (`--on-demand` optional), ephemeral zero-ingress VPC with Cloud NAT and `max_run_duration = 5400 s`.
- **Execution mode**: `container`, host networking on GCP (`--network=host`), published loopback ports on local runs (`127.0.0.1:<ephemeral>`).
- **Container limits**: `4` CPUs, `8192` MB memory, `RLIMIT_NOFILE = 1048576` (on GCP; bounded by host hard `RLIMIT_NOFILE` in rootless local Podman).
- **Host tuning & hygiene**: Shared GCP host sysctl/limits applied once at `prepare-host` and recorded in `hosts/e<E>/<role>.json`; page cache dropped on the SUT host before every unit.

## Metrics and verdict

- **Headline metric**: `max_rps_within_slo` — highest stage `rps` (successful `2xx` responses per measured hold second, excluding `settle_s`) among eligible stages (`loadgen` CPU `<= 75 %`) meeting the SLO (`p99 <= 100 ms` and `error_rate <= 0.001`).
- **Secondary metrics**: `peak_rps`, stage and SLO latency percentiles (`p50`, `p90`, `p95`, `p99`, `p999` from single unaveraged HDR histograms per stage/interval), `error_rate`, whole-machine `sut_cpu_pct` (`total`, `user`, `system`, `softirq`) and `sut_container_cpu_pct`, working-set and anonymous memory (`mem_mb_idle`, `mem_mb_at_slo`, `mem_mb_max`), `sut_net_mbps`, `rps_per_vcpu`, `startup_ms`, `image_size_bytes`, and `usd_per_million_requests` (on-demand and Spot).
- **Saturation rule**: A unit is `saturated` when at least one stage misses the SLO, delivers `< 90 %` of `offered_rps` (`clients / think_time`), or reaches `sut_cpu_pct.total >= 95 %`. Unsaturated units receive the `not_saturated` warning and are lower bounds that cannot rank candidates.
- **Verdict rule** (per scenario, on `max_rps_within_slo`, per `specs/PLATFORM.md` section 10.1): Conclusive only when every candidate has a value, is valid, and is saturated, and either (a) with 3 or more trials, the leader's minimum exceeds the runner-up's maximum, or (b) with fewer than 3 trials, `margin_pct >= 10 %`. A single trial measures no run-to-run variation.

## How it was built

1. **Reference inspection & version audit**: Inspected `antonputra/tutorials/lessons/278` via the GitHub API (`Cargo.toml`, `Cargo.lock`, `src/main.rs`, `build.zig`, `build.zig.zon`, `src/main.zig`, `tests/config.yaml`). Checked upstream registries on 2026-12-03: `bernardassan/zzz`'s `zig-0.15.2` branch was deleted upstream, while official `tardy-org/zzz` `v0.3.3` shipped on 2026-10-28 for Zig `0.17.0+` and Zig `0.17.1` shipped on 2026-11-02. Adopted Rust `1.100.1` + `actix-web` `4.20.0` and Zig `0.17.1` + official `tardy-org/zzz` `v0.3.3`, keeping lesson 278's optimization profiles.
2. **Rust candidate (`sut/rust-actix/`)**: Implemented `GET /hello` (`&'static str`), `GET /json` (`web::Json<JsonPayload>`, serialized via `serde_json` on every request), `WORKERS` env parsing (default `4`), `.backlog(8192)` (raising Actix Web's `1024` default), `.max_connections(16384)` per worker, and `.keep_alive(KeepAlive::Os)` (replacing Actix Web's 5 s default so long-lived idle keep-alive connections survive stage transitions and the 8,000-connection hold test). Generated `Cargo.lock` inside `rust:1.100.1-slim-bookworm`, verified `cargo clippy --all-targets --locked -- -D warnings` with zero warnings, and built a 27.8 MB distroless `nonroot` image.
3. **Zig `io_uring` failure under container seccomp**: Initial `sut/zig-zzz/src/main.zig` followed `zzz`'s example and used `tardy.Tardy(.auto)` (which selects `io_uring` at comptime on Linux >= 5.1). Running the compiled binary inside default rootless Podman immediately exited `1` with `error: SystemOutdated` because both Podman and Docker (`moby/profiles` `seccomp/default.json`) block `io_uring_setup` in their default seccomp profiles. Switched to `tardy.Tardy(.epoll)`, which works under default unprivileged container seccomp and matches Actix Web's Tokio/`mio` `epoll` backend.
4. **Zig package fetch inside rootless Podman**: Running `zig build` directly inside `podman build` failed with `error: unable to create fetch stream: NameServerFailure` due to Zig's pure-Zig DNS resolver against Podman's `pasta` `/etc/resolv.conf`, while `curl` (glibc DNS) succeeded. Pre-seeded `ZIG_GLOBAL_CACHE_DIR` in the builder stage by downloading the four commit-pinned GitHub tarballs (`zzz`, `secsock`, `tardy`, `bearssl`) via `curl` and registering each with `zig fetch`, letting Zig cryptographically verify every package hash against `build.zig.zon` during `zig build -Doptimize=ReleaseFast`.
5. **Zig 8,000-connection crash investigation & fix**:
   - First attempt with `max_connection_count = null` (zzz default `.grow` pool, initial `1024` slots/worker) passed 2,000 connections but crashed with exit `139` (`SIGSEGV`) at 8,000 connections as workers exceeded 1,024 active connections and reallocated active pool slices across coroutine yields.
   - Second attempt enabled `.pooling = .static` (`max_connection_count = 4096`/worker) on a single listening socket shared across 4 `epoll` threads; `ReleaseSafe` (unstripped) revealed a `reached unreachable code` panic in `tardy/src/aio/syscall.zig:1428` (`epoll_wait` under multi-thread shared-fd contention), while `WORKERS=1` passed 8,000 connections cleanly.
   - Fix: allocated one `SO_REUSEPORT` TCP listening socket per worker thread (`sockets[rt.id]`, using `tardy.net.Socket`'s existing `SO_REUSEPORT` flag) together with `.pooling = .static`, `size_tasks_initial = max_conns_per_worker + 64`, and `max_connection_count = max_conns_per_worker` (`4096`/worker at `WORKERS=4`, scaling to keep `>= 16384` total capacity for smaller `WORKERS`). Rebuilt and verified 8,000 simultaneous keep-alive connections held idle for 10 s and reused for `/json` with zero errors.
6. **Conformance, connection-capacity, and local sanity checks**: Verified byte-identical bodies on `/hello` (13 B) and `/json` (52 B) via `curl` + `cmp` and raw HTTP socket checks, recorded exact keep-alive response headers and sizes above, verified zero log lines from both containers, proved 8,000 simultaneous idle keep-alive connections held 10 s and reused on both candidates, and ran one 30-second local sanity check per candidate (zero errors; local numbers kept for developer notes only and never published).

## Verification status

- **Manifest, scenarios, spec, README, and Terraform validation**: *exercised locally* — `./bench validate rust-vs-zig-http` passed 10/10 checks (0 WARN, 0 FAIL); `./bench plan rust-vs-zig-http` resolved all 4 units cleanly.
- **End-to-end local smoke pipeline**: *exercised locally* — `./run_benchmark.sh rust-vs-zig-http --local --yes` ran all 4 smoke units (`plaintext` and `json` for both candidates) end to end through the unpacked bundle, `sut` and `loadgen` agents, `ramp-http` driver, `node_exporter`, `cgroup_exporter`, Prometheus, and normalizer with conformance passing and 0 errors (outputs kept under `.bench_work/`, never registered).
- **Container builds**: *exercised locally* with `podman 5.8.6` (`rust-actix`: ~27.8 MB, `nonroot`; `zig-zzz`: ~25.4 MB, `nonroot`).
- **Rust static checks**: *exercised locally* — `cargo clippy --all-targets --locked -- -D warnings` passed with 0 warnings in `rust:1.100.1-slim-bookworm`.
- **Conformance & byte identity**: *exercised locally* — `/hello` (13 B) and `/json` (52 B) verified byte-identical across both containers with `curl` + `cmp` and raw HTTP/1.1 keep-alive inspection; 0 log lines emitted by either server.
- **8,000 concurrent idle keep-alive connections**: *exercised locally* — both containers opened 8,000 simultaneous keep-alive connections (`GET /hello`), held all 8,000 idle for 10 s, and reused all 8,000 (`GET /json`) with 0 errors.
- **30-second local sanity run**: *exercised locally* — 15 s `/hello` + 15 s `/json` against each container with 0 errors (local notes only; not published).
- **CI**: *not yet exercised*.
- **GCP cloud run**: *not yet exercised* (no cloud run has been performed; stage ramp remains provisional until calibrated on GCP).

## Known limits

- **Closed-loop load model**: `ramp-http` runs fixed client loops that wait for each response plus `think_time_ms` before issuing the next request. When the SUT slows down, offered load drops automatically (coordinated omission); results show throughput and latency under bounded concurrency, not open-loop constant-arrival-rate queuing behavior.
- **Provisional ramp**: The `500 -> 8000` client ramp at `10 ms` think time (max theoretical offered rate `800,000 RPS`) has not yet been calibrated on `c4-standard-4` vs `c4-standard-16` in GCP and may need adjustment after the first cloud run if either candidate fails to saturate or the load generator exceeds `75 %` CPU.
- **Single-trial default**: Running with `--trials 1` measures no run-to-run variance across VM placements or noisy neighbors; conclusive verdicts with 1–2 trials require a `>= 10 %` margin, and multi-trial runs (`--trials 3`) are needed for tighter comparisons.
- **Container seccomp excludes `io_uring`**: Both candidates run on Linux `epoll` under default unprivileged container seccomp. Native bare-metal runs allowing `io_uring` could differ for `zzz` (and for `io_uring`-based Rust runtimes).
- **Minor wire header difference**: On `/hello`, `rust-actix` transmits 15 additional header bytes per response (`date` and `; charset=utf-8`), which is negligible on LAN/VPC bandwidth at small bodies but documented for completeness.
- **Synthetic micro-endpoints**: `/hello` and `/json` isolate HTTP parsing, scheduling, socket I/O, and tiny-object serialization; they do not represent applications dominated by database queries, TLS handshakes, or large payloads.

## Runs

No GCP run has been recorded yet.
