# Platform contract

Everything in this repository agrees with this file: the benchmark manifest, the
runner, the agents that run on the benchmark machines, the load drivers, the
telemetry, the result files, the reports and the site. If code and this file
disagree, one of them is wrong: fix both in the same commit.

MUST, SHOULD and MAY have their usual meaning.

## 0. Implementation status

Kept by hand. A row moves to the right only when someone has actually run it (or `partial`, naming the `run_id` and exact scope).

| Area | Written | Exercised locally | Exercised in CI | Exercised on GCP |
|---|---|---|---|---|
| Manifest, validation, job resolution | yes | yes | no | n/a |
| Agents and bus (file backend) | yes | yes | no | partial (`20261204-053047-06c7d62`: `sut` and `loadgen` agents; file bus `n/a`) |
| Bus (GCS backend) | yes | n/a | n/a | yes (`20261204-053047-06c7d62`) |
| `ramp-http` load driver | yes | yes | no | yes (`20261204-053047-06c7d62`) |
| `k6` and `custom` drivers | yes | yes | no | no |
| Telemetry and normalization | yes | yes | no | yes (`20261204-053047-06c7d62`) |
| Reports, READMEs, site | yes | yes | no | partial (`20261204-053047-06c7d62`: collection, registration, reports/READMEs; Pages not exercised) |
| Terraform, placement, cleanup | yes | n/a | no | partial (`20261204-053047-06c7d62`: create, bootstrap, destroy, cleanup audit; failover, preemption, budget stop not exercised) |
| `vm-tier` topology and dependency host | yes | yes | no | no |
| `native` execution | yes | yes | no | no |

- **Exercised on GCP (`20261204-053047-06c7d62`)**: Terraform create and destroy, `bootstrap.sh`, GCS bus, `sut` and `loadgen` agents, `ramp-http`, telemetry (`node_exporter`, `cgroup_exporter`, Prometheus, collection, normalization), registration, and cleanup audit.
- **Not yet exercised**: zone failover, preemption recovery, budget stop, `k6`, `custom`, `vm-tier`, `native`, CI, and Pages.

## 1. Vocabulary

| Term | Meaning |
|---|---|
| benchmark | One directory `benchmarks/<slug>/`: a question, the candidates that answer it, the workload, the results. |
| candidate | One implementation under test, for example `rust-actix`. |
| SUT | System under test: the candidate that is running right now on the `sut` host. |
| scenario | One workload (a request and a load shape) that every candidate receives. |
| stage | One fixed load level inside a scenario. Stage 0 is the warm-up; measured stages start at 1. |
| unit | One execution of one candidate under one scenario in one trial. |
| trial | One pass over every scenario x candidate unit. |
| run | One invocation of the runner. Has a `run_id` and one or more trials. |
| epoch | Provisioning generation inside a run. Starts at 1; +1 every time the machines are replaced. |
| host role | `sut`, `loadgen`, or `dependency` (optional). |
| provider | Where the hosts come from: `local` (this machine, containers) or `gcp` (Terraform). |
| bus | The object store that carries all coordination and all outputs of a run. |
| profile | `full` (the scenarios as written) or `smoke` (a few seconds, for local checks and CI). |

`run_id` is `<UTC YYYYMMDD-HHMMSS>-<7-char git commit>`, for example
`20261204-031500-abc1234`: lower case, 23 characters, valid inside GCP resource
names and label values.

`unit_id` is `t<trial>-<scenario>-<candidate>`, for example `t1-plaintext-rust-actix`.

Names of benchmarks, candidates and scenarios match `^[a-z0-9]+(-[a-z0-9]+)*$`.

## 2. Repository layout

```text
LICENSE  README.md  AGENTS.md  .env.example  .gitignore  pyproject.toml
bench                      executable: python3 -m helpers.runner "$@"
run_benchmark.sh           executable: ./bench run "$@" (one command, whole lifecycle)
.github/workflows/         ci.yml, pages.yml
docs/images/               images used by the README and the site
specs/                     PLATFORM.md (this file), INSTRUCTIONS.md, TEMPLATE.md, <slug>.md
results/index.json         generated catalog of every registered run
benchmarks/<slug>/         benchmark.yaml, README.md, sut/<candidate>/, workload/, results/
helpers/common/            bus, process runner, logging, ids, json helpers   (stdlib only)
helpers/runner/            CLI, manifest, validation, lifecycle, local provider, results, git, scaffold
helpers/runner/gcp/        GCP provider: preflight, terraform, placement, supervision, cleanup, pricing
helpers/agent/             what runs on the hosts: sut, loadgen, dependency   (stdlib only)
helpers/telemetry/         exporters, Prometheus control, sample collection, normalization (stdlib only)
helpers/load/              drivers.py and one directory per driver: ramp-http/, k6/, custom/
helpers/infra/             Terraform (network, storage, vm-pair, vm-tier), bootstrap script, pricing
helpers/reporting/         charts_svg.py, markdown.py, site_builder.py, assets/
tests/<area>/              pytest suites; tests/fixtures/ holds synthetic data only
```

Git-ignored working state lives in `.bench_work/` (run folders, Terraform state,
logs, downloads) and `_site/` (built site).

A benchmark owns only its own directory and `specs/<slug>.md`. Anything two
benchmarks would both need belongs in `helpers/`.

## 3. Benchmark manifest

### 3.1 `benchmarks/<slug>/benchmark.yaml`

```yaml
schema_version: 1
slug: rust-vs-zig-http                # MUST equal the directory name
title: "Rust (Actix Web) vs Zig (zzz): HTTP server"
summary: "One line for the catalog."
question: "The question this benchmark answers, in one or two sentences."
tags: [http, rust, zig]
inspired_by: "https://youtu.be/F8p4L3MFuEs"   # optional

topology:
  kind: vm-pair                       # vm-pair | vm-tier
  arch: amd64                         # amd64 | arm64
  hosts:
    sut:     {machine_type: c4-standard-4}
    loadgen: {machine_type: c4-standard-16}
    # dependency: {machine_type: ...}       vm-tier only

sut:
  execution: container                # container | native
  port: 8080
  resources: {cpus: 4, memory_mb: 8192}     # limits applied to every candidate alike
  readiness: {path: /hello, status: 200, timeout_s: 60}
  env: {}                             # given to every candidate

candidates:                           # two or more
  - name: rust-actix
    display_name: "Rust · Actix Web"
    language: Rust
    language_version: "<exact>"       # MUST match what the Dockerfile pins
    framework: actix-web
    framework_version: "<exact>"      # MUST match the lock file
    color: "#D9822B"                  # optional, used by every chart
    source: sut/rust-actix            # build context containing a Dockerfile ...
    # image: "registry/name@sha256:..."     ... or a public image pinned by digest
    env: {WORKERS: "4"}
    tuning: {workers: "4", build: "release, lto=fat, codegen-units=1, panic=abort"}

dependencies: []                      # vm-tier only; see 7.4

conformance:                          # one or more; every scenario request MUST be covered
  - name: hello
    request: {method: GET, path: /hello}
    expect:
      status: 200
      body: "Hello, world!"           # exactly one of: body | json | body_sha256
      headers: {content-type: "text/plain"}   # actual value MUST start with this

parity:                               # the fairness matrix
  - {id: build,       aspect: "Build optimisation",    values: {rust-actix: "...", zig-zzz: "..."}}
  - {id: concurrency, aspect: "Worker threads",        same: "4, one per vCPU"}
  - {id: resources,   aspect: "CPU and memory limit",  same: "4 CPUs, 8192 MB"}
  - {id: workload,    aspect: "Requests and responses", same: "identical requests, byte-identical bodies"}
  - {id: tuning,      aspect: "Non-default settings",  values: {rust-actix: "...", zig-zzz: "..."}}
```

Rules:

- Rows with the ids `build`, `concurrency`, `resources`, `workload` and `tuning`
  are REQUIRED in `parity`. More rows MAY follow. Each row has exactly one of
  `same` (a string) or `values` (one entry for every candidate, no others).
- A candidate has exactly one of `source` or `image`. An `image` MUST be pinned
  by digest. A `Dockerfile` MUST pin its base images by tag or digest and MUST
  NOT use `latest`.
- `sut.resources` MUST fit the `sut` machine type.
- With `execution: native`, `source` contains `build.sh` and `run.sh` instead of
  a `Dockerfile` (see 7.5).

### 3.2 `benchmarks/<slug>/workload/scenarios.yaml`

```yaml
schema_version: 1
defaults:
  driver: ramp-http                   # ramp-http | k6 | custom
  interval_s: 2                       # width of one time-series bucket
  settle_s: 3                         # start of each stage left out of the stage numbers
  think_time_ms: 10                   # pause of each client between response and next request
  think_time_jitter: 0.1              # +/- fraction, seeded
  request_timeout_ms: 1000
  idle_sample_s: 5                    # SUT up, no load: idle memory and CPU
  cooldown_s: 20                      # after the SUT is stopped
  warmup: {clients: 500, duration_s: 15}
  slo: {p99_ms: 100, max_error_rate: 0.001}
scenarios:
  - name: plaintext
    title: "Plaintext"
    description: "What it sends and what it expects back."
    request: {method: GET, path: /hello}       # headers: {}, body: "...", body_file: workload/x
    stages: {ramp: {from_clients: 500, to_clients: 8000, steps: 16, duration_s: 15}}
    # or an explicit list: stages: [{clients: 500, duration_s: 15}, ...]
profiles:
  smoke:                              # REQUIRED
    defaults: {interval_s: 1, settle_s: 1, idle_sample_s: 1, cooldown_s: 1,
               warmup: {clients: 8, duration_s: 2}}
    stages: {ramp: {from_clients: 8, to_clients: 32, steps: 3, duration_s: 4}}
```

Rules:

- A scenario MAY override any key of `defaults`.
- `ramp` expands to `steps` stages with client counts spread linearly from
  `from_clients` to `to_clients` (both included, rounded to integers).
- Every stage needs `duration_s >= settle_s + 2 * interval_s`.
- The `smoke` profile is merged over `defaults`, and its `stages` replace the
  stages of every scenario. It MUST finish each unit in under 30 seconds.
- For `driver: k6` a scenario gives `script: workload/<file>.js`; for
  `driver: custom` it gives `image` and `command` (see 8.4).

## 4. The job

The runner resolves manifest + scenarios + options into one `job.json`. Agents
read only this file; they never parse YAML.

```jsonc
{
  "schema_version": 1,
  "run_id": "20261204-031500-abc1234",
  "provider": "gcp",                    // gcp | local
  "profile": "full",                    // full | smoke
  "git": {"commit": "<40 hex>", "dirty": false},
  "trials": 1,
  "benchmark": {"slug": "...", "title": "...", "summary": "...", "question": "...", "tags": [], "inspired_by": null},
  "topology": {"kind": "vm-pair", "arch": "amd64", "hosts": {"sut": {"machine_type": "..."}, "loadgen": {"machine_type": "..."}}},
  "sut": {"execution": "container", "port": 8080, "resources": {"cpus": 4, "memory_mb": 8192},
          "readiness": {"path": "/hello", "status": 200, "timeout_s": 60}, "env": {}},
  "candidates": [{"name": "...", "display_name": "...", "language": "...", "language_version": "...",
                  "framework": "...", "framework_version": "...", "color": "...", "env": {}, "tuning": {},
                  "build": {"context": "benchmarks/<slug>/sut/<name>", "dockerfile": "Dockerfile"},   // or
                  "image": null}],
  "dependencies": [],
  "conformance": [],
  "parity": [],
  "scenarios": [{"name": "...", "title": "...", "description": "...", "driver": "ramp-http",
                 "request": {"method": "GET", "path": "/hello", "headers": {}, "body_b64": null},
                 "warmup": {"clients": 500, "duration_s": 15},
                 "stages": [{"clients": 500, "duration_s": 15}],          // always expanded
                 "think_time_ms": 10, "think_time_jitter": 0.1, "request_timeout_ms": 1000,
                 "interval_s": 2, "settle_s": 3, "idle_sample_s": 5, "cooldown_s": 20,
                 "slo": {"p99_ms": 100, "max_error_rate": 0.001}}],
  "units": [{"unit_id": "t1-plaintext-rust-actix", "trial": 1, "scenario": "plaintext", "candidate": "rust-actix"}],
  "network": {"mode": "host",           // host on gcp | published on local
              "ports": {"sut": 8080, "node_exporter": 9100, "cgroup_exporter": 9101,
                        "prometheus": 9090, "driver_metrics": 9102}},
  "images": {"node_exporter": "<pinned>", "prometheus": "<pinned>", "k6": "<pinned>"},
  "limits": {"unit_timeout_s": 420, "run_timeout_s": 5400}
}
```

`units` is the execution order and the only place where it is decided:

```text
for trial in 1..trials:
    order = candidates rotated left by (trial - 1)
    for scenario in scenarios:
        for candidate in order:
            unit
```

Tool images (`images`) come from `helpers/telemetry/images.json` and are pinned
by tag and digest.

## 5. What happens in a unit

The `loadgen` agent drives; the `sut` agent obeys.

1. **Start.** No SUT is running. On gcp the SUT host drops its page cache. The
   candidate starts as a fresh process with the limits of `sut.resources` and a
   file-descriptor limit of 1048576. The SUT agent polls the readiness request on
   `127.0.0.1` every 50 ms; `startup_ms` is the time from process start to the
   first expected answer.
2. **Conformance.** From the loadgen host, every conformance check MUST pass. A
   failure fails the run: the candidates are not doing the same work. The
   response to the scenario request is recorded (status, header bytes, body bytes).
3. **Idle sample.** `idle_sample_s` with no load.
4. **Load.** The driver runs the warm-up and then the stages.
5. **Samples.** The loadgen agent reads the host samples of the unit from Prometheus.
6. **Stop.** The SUT is stopped and removed; exit code, OOM kill, restart count
   and the tail of its log are recorded.
7. **Record.** Outputs go to the bus; `unit.json` is written last and marks the
   unit as complete.
8. **Cool-down.** `cooldown_s`.

Fairness rules that code MUST enforce, not only document:

- every candidate gets a fresh process for every unit;
- all units of a trial run on the same `sut` machine instance (see epochs, 7.3);
- the order of candidates rotates between trials;
- the same limits, host tuning, driver, driver configuration and network path
  apply to every candidate;
- nothing else of the benchmark runs on the SUT host during a unit except the
  two exporters and the idle agent.

## 6. The bus

One prefix per run. Every write replaces a whole object.

```python
# helpers/common/bus.py  (stdlib only)
class Bus(Protocol):
    def put_bytes(self, key: str, data: bytes, *, if_absent: bool = False) -> bool: ...
    def put_json(self, key: str, obj: object) -> None: ...
    def put_file(self, key: str, path: Path) -> None: ...
    def get_bytes(self, key: str) -> bytes | None: ...      # None when missing
    def get_json(self, key: str) -> object | None: ...
    def get_file(self, key: str, path: Path) -> bool: ...
    def exists(self, key: str) -> bool: ...
    def list(self, prefix: str = "") -> list[str]: ...      # sorted keys
    def delete(self, key: str) -> None: ...
    def wait_json(self, key: str, *, timeout_s: float, poll_s: float = 2.0) -> object: ...  # BusTimeout

def open_bus(url: str, *, token_provider: Callable[[], str] | None = None) -> Bus: ...
```

- `file:///abs/dir`: a directory; writes are atomic (temporary file, then rename).
- `gs://bucket/prefix`: the GCS JSON API over HTTPS with `http.client` or
  `urllib`. On a host the token comes from the metadata server; the runner
  passes a provider that calls `gcloud auth application-default print-access-token`.
  No `gcloud` or `gsutil` process is ever started on a benchmark host.

Keys:

| Key | Writer | Content |
|---|---|---|
| `job.json` | runner | The job (section 4). Never rewritten. |
| `bundle.tar.gz` | runner | `helpers/` without `helpers/infra/`, plus `benchmarks/<slug>/` without `results/`. |
| `control/epoch.json` | runner | `{"epoch": 1, "reason": "initial" or "preemption", "at": "<UTC>"}` |
| `hosts/e<E>/<role>.json` | each agent | Host facts: `instance_id`, `machine_type`, `zone`, `internal_ip`, `vcpus`, `memory_mb`, `arch`, `cpu_model`, `kernel`, `os`, `image`, `container_runtime`, `host_tuning`. |
| `heartbeat/<role>.json` | each agent | `{"ts", "epoch", "phase", "unit_id", "detail"}` every 10 s. |
| `sut/ready-e<E>.json` | sut | Per candidate: `image`, `image_size_bytes`, `build_seconds`. In `published` mode, also `host` and `ports: {"node_exporter", "cgroup_exporter"}`. |
| `cmd/e<E>/<seq>.json` | loadgen | `{"seq", "verb": "start" or "stop" or "shutdown", "candidate", "unit_id"}`; `seq` is 6 digits from `000001`. |
| `ack/e<E>/<seq>.json` | sut | `{"seq", "ok", "error", ...}`; `start` adds `started_at`, `startup_ms`, `cgroup` (and `port` in `published` mode); `stop` adds `exit_code`, `oom_killed`, `restarts`, `log_tail`. |
| `units/e<E>/<unit_id>/driver/summary.json`, `intervals.jsonl` | loadgen | Driver output (8.2). |
| `units/e<E>/<unit_id>/host_raw.json` | loadgen | Host samples (9.3). |
| `units/e<E>/<unit_id>/unit.json` | loadgen | Written last. `unit_id`, `trial`, `scenario`, `candidate`, `epoch`, `sut_instance_id`, `started_at`, `finished_at`, `load_started_at`, `idle_started_ts`, `idle_finished_ts`, `conformance`, `response_sample`, `start`, `stop`, `status: "ok"`. |
| `trials/t<N>.json` | loadgen | `{"trial", "epoch", "sut_instance_id", "units": [...]}`: the trial is complete and these are its valid units. |
| `status/complete.json` | loadgen | Every trial is complete. |
| `status/failed.json` | any agent | `{"role", "epoch", "phase", "error", "log_tail"}`: a failure that a retry will not fix. |
| `logs/<role>-e<E>.log` | each agent | Uploaded at every phase change and at exit. |

## 7. Agents

`python3 -m helpers.agent <sut|loadgen|dependency> --bus <url> [--work-dir <dir>]`,
started from the unpacked bundle. Standard library only, Python 3.10 or newer.

Every agent: reads `job.json` and `control/epoch.json`, writes its host facts,
keeps a heartbeat from a background thread (so blocking builds/pulls keep beating
every 10 s while the main thread updates phase/unit/detail), logs to a file that
it uploads, and on a failure that a retry cannot fix writes `status/failed.json`
(with `if_absent=True`, before any fatal `ack`) and exits 1. A TCP connect
timeout from `loadgen` to `sut` reports that the network path is blocked and
names the firewall rule (`perfbench-<run_id>-loadgen-to-sut`).

### 7.1 `sut`

`prepare-host` (all roles on gcp: sysctl and limits, plus stopping
`unattended-upgrades`, `apt-daily.timer`, `apt-daily-upgrade.timer` and their
services ignoring errors, all recorded in `host_tuning`) ->
`exporters` (9.1) -> `build` (every candidate, one after the other; pulled when
it is an `image`) -> writes `sut/ready-e<E>.json` -> `serve`: executes the
commands of its epoch in `seq` order and acknowledges each. It polls every
second while idle and every five seconds while a candidate is running.
`shutdown` stops everything it started and exits 0.

### 7.2 `loadgen`

`prepare-host` -> `tools` (node exporter for itself, Prometheus, driver images)
-> waits for `sut/ready-e<E>.json` -> for every trial without `trials/t<N>.json`:
runs its units in job order, then writes the trial marker -> sends `shutdown`,
writes `status/complete.json`, exits 0.

### 7.3 Epochs: what a lost machine costs

A Spot machine can disappear at any moment. The rule that keeps results fair
and the code simple: **the unit of retry is the trial.** When the runner sees a
machine gone, it replaces *all* hosts, writes `control/epoch.json` with the next
epoch, and the new agents start again. Trials that already have a marker are
kept. The interrupted trial starts again from its first unit; its partial
outputs stay under the old epoch prefix and are never used. So every candidate
of a trial is always measured on the same `sut` instance.

### 7.4 `dependency` (vm-tier)

`dependencies` entries: `{name, image (digest), port, env, readiness: {tcp: <port>}
or {http: {port, path}}, reset: {command: [...]}}`. The agent starts each
service once, writes `dependency/ready-e<E>.json` with its address, and before
each unit runs the `reset` command of each service when the loadgen agent asks
(`cmd` verb `reset`, same command/ack keys with role `dependency` under
`cmd/e<E>/dep-<seq>.json`). Candidates receive `PERFBENCH_DEP_<NAME>_HOST` and
`PERFBENCH_DEP_<NAME>_PORT`.

### 7.5 Containers and native execution

- Runtime: `docker`, else `podman`; `PERFBENCH_CONTAINER_RUNTIME` overrides.
- Everything the platform creates carries the labels `perfbench=true` and
  `perfbench.run=<run_id>` and a name starting with `perfbench-<run_id>-`.
  Agents stop and remove only what carries their own run label. They never
  prune, and never touch a container, image, volume or network they did not create.
- Built images are tagged `perfbench-<slug>-<candidate>:<12 hex of the context hash>`.
- Network: `host` on gcp. On `local`, the SUT publishes its port on
  `127.0.0.1:<free port>`; tools use host networking with free ports. No fixed
  port is ever bound on a workstation.
- The cgroup of a running SUT is found from its process id through
  `/proc/<pid>/cgroup`, never from a path pattern.
- `native`: `build.sh` runs once at `build`; `run.sh` runs under
  `systemd-run` (a transient unit with `CPUQuota`, `MemoryMax`, `LimitNOFILE`),
  so it has a cgroup like a container has.

## 8. Load drivers

### 8.1 Interface

```python
# helpers/load/drivers.py
def run_driver(scenario: dict, target: dict, out_dir: Path, *, job: dict, runtime: ContainerRuntime) -> None
def validate_driver_output(out_dir: Path) -> None      # raises on a contract violation
```

`target` is `{"scheme": "http", "host": "<address>", "port": <int>}`. After
`run_driver` returns, `out_dir` holds the two files of 8.2.

### 8.2 Output contract (every driver)

`intervals.jsonl`, one line per `interval_s`, in time order:

```jsonc
{"t_s": 0.0, "t_end_s": 2.0, "ts": 1764818100.0,       // seconds since load start; unix time of the bucket start
 "stage": 0, "phase": "warmup",                        // warmup | settle | hold
 "clients": 500, "requests": 99812, "ok": 99812,
 "errors": {"timeout": 0, "connect": 0, "http_4xx": 0, "http_5xx": 0, "other": 0},
 "rps": 49906.0, "bytes_in": 13075372,
 "latency_ms": {"p50": 0.41, "p90": 0.80, "p95": 1.02, "p99": 2.20, "p999": 5.10, "max": 9.93, "mean": 0.52}}
```

`summary.json`:

```jsonc
{"driver": "ramp-http", "driver_version": "0.1.0", "started_at": "<UTC>", "finished_at": "<UTC>",
 "load_started_ts": 1764818100.0,
 "config": {},                                          // what the driver was given
 "stages": [{"stage": 1, "clients": 500, "duration_s": 15, "measured_s": 12.0,
             "requests": 0, "ok": 0, "errors": {}, "error_rate": 0.0, "rps": 0.0, "bytes_in": 0,
             "latency_ms": {"p50": 0, "p90": 0, "p95": 0, "p99": 0, "p999": 0, "max": 0, "mean": 0}}],
 "totals": {"requests": 0, "ok": 0, "errors": {}, "error_rate": 0.0, "measured_s": 0.0},
 "response_sample": {"status": 200, "headers_bytes": 118, "body_bytes": 13}}
```

Definitions, binding for every driver:

- `rps` counts successful responses only (`ok`), divided by the measured time.
- A stage is measured over its `hold` part: the stage without its first
  `settle_s` seconds. `measured_s` is the length of that part.
- `error_rate` = errors / requests in the measured part.
- Percentiles of a stage come from one histogram of all its measured requests.
  Percentiles are never averaged and never taken over other percentiles.
- Latency of a request is the time from starting to write it to having read the
  whole response. Only successful (`ok`) responses enter the histogram; timed-out,
  connect, and HTTP 4xx/5xx error responses are excluded. When an interval or
  stage has 0 histogram samples, all `latency_ms` fields are `null`;
  `response_sample` is `null` if zero HTTP responses were received; when
  present, `response_sample.headers_bytes` counts the wire length of header
  lines only (`Name: value\r\n`), excluding the HTTP status line and the
  terminating blank line (`\r\n`), matching conformance.
- Closed-loop drivers include `"load_model": "closed-loop"` in `summary.json`
  and report `"think_time_ms_actual"` per stage when `think_time_ms > 0`.

### 8.3 `ramp-http`

Rust, in `helpers/load/ramp-http/`, built into a container image on the loadgen
host. Model: a *client* is one keep-alive HTTP/1.1 connection that loops:
send, read the whole response, sleep `think_time_ms` (with jitter), repeat.
A stage holds `clients` such loops. Going into a stage, added clients are
started evenly over the settle time. This is a closed-loop model, the same one
the reference video's tester uses (`request_delay_ms`): offered load is
`clients / think_time` while the server keeps up, and falls behind it when the
server slows down. Results MUST say so and MUST NOT present it as an open-loop
(constant arrival rate) measurement.

- Config: one JSON file (`--config`), fields as in the job scenario plus
  `target`, `out_dir`, `threads` (0 = all cores), `seed`, `connect_timeout_ms`.
- Histograms: HDR, microsecond resolution, 3 significant digits, per interval
  and per stage.
- Failed connects are retried with back-off and counted as `connect` errors.
- `--metrics-addr` MAY expose the current numbers in Prometheus text format.
- It MUST out-run the SUT: thread-per-core design, no shared hot-path locks, and
  sleep-overshoot compensation so mean actual think time at 10 ms stays within 1 %.

### 8.4 `k6` and `custom`

- `k6`: runs the pinned k6 image with the scenario `script`; stage `clients` are
  virtual users; the wrapper turns k6 output into the files of 8.2.
- `custom`: runs `command` in `image` with `PERFBENCH_TARGET_HOST`,
  `PERFBENCH_TARGET_PORT`, `PERFBENCH_OUT_DIR` and `PERFBENCH_SCENARIO_JSON`;
  the command MUST write the files of 8.2 itself.

## 9. Telemetry

### 9.1 On the SUT host

- **node exporter** (pinned image), collectors `cpu`, `meminfo`, `netdev`,
  `loadavg`, `stat`, `netstat`, `sockstat`, `filefd`, `time` only.
- **cgroup exporter**: `python3 -m helpers.telemetry.cgroup_exporter --port <p>
  --pointer <file>`. The SUT agent writes `{"candidate", "cgroup"}` to the
  pointer file at `start` and removes it at `stop`. The exporter does no work
  between scrapes. Metrics, all with a `candidate` label:
  `perfbench_sut_up`, `perfbench_sut_cpu_usage_seconds_total{mode=total|user|system}`,
  `perfbench_sut_memory_bytes{kind=current|anon|file|inactive_file|working_set|peak}`
  (`working_set` = `current` - `inactive_file`), `perfbench_sut_pids`,
  `perfbench_sut_cpu_throttled_seconds_total`, `perfbench_sut_cpu_throttled_periods_total`,
  `perfbench_sut_read_time_seconds` (Unix timestamp when the cgroup files were read on an active scrape).

### 9.2 On the loadgen host

Prometheus (pinned image), scrape interval 2 s, jobs `sut_node`, `sut_cgroup`,
`loadgen_node`. Nothing of Prometheus runs on the SUT host.

### 9.3 `host_raw.json`

`helpers.telemetry.collect.collect_host_samples(prom_url, start_ts, end_ts) -> dict`.
Raw samples with their own timestamps; counters stay counters. No PromQL `rate()`.
Counter dicts (`cpu_seconds`, `container_cpu_seconds`, `container_throttled_seconds`,
`net_bytes`, `tcp_retrans_segs`) also record `"read_ts": []` alongside `"ts": []`
when `node_time_seconds` or `perfbench_sut_read_time_seconds` is collected.

```jsonc
{"schema_version": 1, "start_ts": 0.0, "end_ts": 0.0, "scrape_interval_s": 2,
 "sut": {"vcpus": 4,
   "cpu_seconds": {"ts": [], "user": [], "system": [], "softirq": [], "irq": [], "iowait": [], "steal": [], "nice": [], "idle": []},
   "container_cpu_seconds": {"ts": [], "total": [], "user": [], "system": []},
   "container_memory_bytes": {"ts": [], "current": [], "anon": [], "working_set": [], "peak": []},
   "container_pids": {"ts": [], "value": []},
   "container_throttled_seconds": {"ts": [], "value": []},
   "net_bytes": {"ts": [], "rx": [], "tx": []},
   "tcp_retrans_segs": {"ts": [], "value": []}},
 "loadgen": {"vcpus": 16, "cpu_seconds": {"ts": [], "user": [], "system": [], "softirq": [], "irq": [], "iowait": [], "steal": [], "nice": [], "idle": []}}}
```

## 10. Normalization and KPIs

`helpers.telemetry.export.build_unit(unit_meta, driver_summary, intervals, host_raw, scenario, *, sut_vcpus, strict) -> dict`

Host counters are turned into rates per driver bucket by interpolating each
counter against its `read_ts` clock (falling back to Prometheus scrape `ts` when
`read_ts` is absent) at the bucket edges. With `strict` (gcp) missing host
samples are an error; without it (local) the affected values are `null`.

```jsonc
{"unit_id": "...", "trial": 1, "scenario": "...", "candidate": "...",
 "series": {"t": [], "stage": [], "clients": [], "rps": [], "error_rate": [],
            "latency_ms": {"p50": [], "p90": [], "p95": [], "p99": [], "p999": []},
            "sut_cpu_pct": {"total": [], "user": [], "system": [], "softirq": []},
            "sut_container_cpu_pct": [],
            "sut_mem_mb": {"working_set": [], "rss": []},
            "sut_net_mbps": {"rx": [], "tx": []},
            "loadgen_cpu_pct": []},
 "stages": [{"stage": 1, "clients": 500, "duration_s": 15, "measured_s": 12.0, "offered_rps": 50000.0,
             "rps": 0.0, "error_rate": 0.0, "errors": {}, "latency_ms": {},
             "sut_cpu_pct": 0.0, "sut_container_cpu_pct": 0.0, "sut_mem_mb": 0.0,
             "loadgen_cpu_pct": 0.0, "meets_slo": true, "loadgen_limited": false}],
 "kpis": {},
 "validity": {"ok": true, "warnings": [], "saturated": true, "loadgen_cpu_pct_max": 0.0,
              "throttled_s": 0.0, "telemetry_complete": true, "conformance_passed": true,
              "sut_restarts": 0, "oom_killed": false}}
```

All arrays in `series` have the length of `t`. Values are numbers or `null`.

Units: CPU is a percentage of the whole machine (0 to 100, all vCPUs busy = 100).
`sut_cpu_pct.total` is host CPU that is not idle and not iowait; it includes
kernel network work that a container's own cgroup does not show, which is why
it, and not the container figure, is the headline CPU number. When `read_ts` is
absent or the bucket's all-modes host CPU rate differs from the host vCPU count
by more than 3% (and no counter reset occurred in that bucket), host CPU
percentages fall back to self-normalizing over all modes (`busy / all_modes`).
Memory is the working set in MB (1 MB = 1,000,000 bytes); `rss` is anonymous memory.

KPIs of a unit:

| KPI | Definition |
|---|---|
| `offered_rps` (stage) | `clients / think_time` using `think_time_ms_actual` when present and `> 0`, else `think_time_ms` (`null` when `<= 0`). |
| `meets_slo` (stage) | `p99 <= slo.p99_ms` and `error_rate <= slo.max_error_rate` (`false` when `p99` is `null`). |
| `loadgen_limited` (stage) | loadgen CPU of the stage above 75 %. Such a stage is not eligible for the two KPIs below. |
| `peak_rps`, `peak_stage` | Highest stage `rps` among eligible stages. |
| `max_rps_within_slo`, `slo_stage` | Highest stage `rps` among eligible stages that meet the SLO; `null` when none does. This is the headline number. |
| `latency_ms_at_slo`, `latency_ms_at_peak` | The percentiles of those stages. |
| `error_rate`, `requests_total`, `errors_total` | Over all measured stage parts. |
| `cpu_pct_at_slo`, `cpu_pct_at_peak`, `cpu_pct_max` | `sut_cpu_pct.total`, stage means. |
| `mem_mb_idle`, `mem_mb_at_slo`, `mem_mb_max` | Working set: idle sample mean, stage mean, highest sample of the unit. |
| `rps_per_vcpu` | `max_rps_within_slo / sut vCPUs`. |
| `startup_ms` | From 5, step 1. |
| `usd_per_million_requests`, `usd_per_million_requests_spot` | `sut price per hour / (max_rps_within_slo * 3600) * 1e6`, on-demand and Spot list price of the snapshot; `null` without a price. Added at run level. |

Let `E` be the stages that are not `loadgen_limited`, in order. `saturated` is true
when `E` is not empty and at least one holds: (1) no stage of `E` meets the SLO,
or the stage of `max_rps_within_slo` is not the last stage of `E`; (2) some
stage of `E` has `sut_cpu_pct.total >= 95`; (3) plateau: with `last` = the last
stage of `E` and `ref` = the latest earlier stage of `E` with
`clients <= 0.8 * clients(last)`, `rps(last) < 1.05 * rps(ref)`. A unit that is
not saturated gets the warning `not_saturated`: the ramp ended before the SUT
reached its limit, so its throughput KPIs are lower bounds and MUST NOT be used
to rank candidates.

Other warnings: `loadgen_cpu_high`, `errors_above_slo`, `cpu_throttled` (raised
when `throttled_s >= 0.01 * unit_measured_s`, i.e. at least 1% of the unit's
measured stage time; `throttled_s` is always recorded),
`cpu_accounting_inconsistent` (a measured stage's mean all-modes host CPU rate
differed from `sut_vcpus` by more than 3%), `telemetry_incomplete`,
`sut_restarted`, `oom_killed`.

### 10.1 Run level

`helpers.runner.results.build_run(job, units, hosts, trials, pricing) -> (summary, timeseries)`

- With several trials, a KPI of a candidate in a scenario is the median over
  trials; `spread` gives minimum and maximum of `max_rps_within_slo` and
  `peak_rps`. The stage table and the series shown first are those of the trial
  whose `max_rps_within_slo` is the median (the lower one for an even count).
- **Verdict** per scenario, on `max_rps_within_slo`: `leader`, `margin_pct`
  (leader over runner-up), `conclusive`, `note`. It is conclusive only when
  every candidate has a value, is valid and saturated, and
  - with 3 or more trials: the leader's minimum is above the runner-up's maximum;
  - with fewer: `margin_pct >= 10`.
  Otherwise `leader` is `null` and `note` says why in plain words. One trial
  measures no run-to-run variation, and reports MUST say so.

## 11. Result files

A run is registered only when provider is `gcp`, profile is `full` and the git
tree was clean. Everything else stays in `.bench_work/`.

```text
benchmarks/<slug>/results/<run_id>/summary.json      indented, human-readable
benchmarks/<slug>/results/<run_id>/timeseries.json   compact, rounded (target: under 300 kB)
benchmarks/<slug>/results/<run_id>/report.md
benchmarks/<slug>/results/<run_id>/charts/<scenario>-{rps,latency,cpu,memory}.svg
benchmarks/<slug>/results/latest.json                {"run_id": "..."}
results/index.json
```

`summary.json` and `timeseries.json` of a registered run are never rewritten.
`report.md`, charts, `latest.json`, `results/index.json` and the generated
README blocks are derived and reproducible: generating them twice gives the same
bytes (no generation timestamps). `./bench report --check` fails when any of
them is stale.

### 11.1 `summary.json`

```jsonc
{"schema_version": 1, "run_id": "...", "profile": "full",
 "benchmark": {"slug": "...", "title": "...", "summary": "...", "question": "...", "tags": [], "inspired_by": null},
 "started_at": "<UTC>", "finished_at": "<UTC>",
 "git": {"commit": "...", "dirty": false},
 "environment": {"provider": "gcp", "region": "...", "zone": "...", "provisioning": "spot",
                 "preemptions": 0, "epochs": 1,
                 "hosts": {"sut": {}, "loadgen": {}},           // host facts of the last epoch
                 "trials": [{"trial": 1, "epoch": 1, "sut_instance_id": "..."}]},
 "pricing": {"snapshot": "helpers/infra/pricing/gcp-YYYY-MM-DD.json", "currency": "USD", "region": "...",
             "sut_usd_per_hour": {"on_demand": 0.0, "spot": 0.0},
             "run_cost_estimate_usd": 0.0, "basis": "compute list price, disks and network not included"},
 "config": {"trials": 1, "sut_resources": {}, "single_trial_margin_pct": 10},
 "candidates": [{"name": "...", "display_name": "...", "language": "...", "language_version": "...",
                 "framework": "...", "framework_version": "...", "color": "...", "tuning": {},
                 "image_size_bytes": 0, "build_seconds": 0.0}],
 "parity": [],
 "scenarios": [{"name": "...", "title": "...", "description": "...", "load": {},
                "results": [{"candidate": "...", "kpis": {}, "spread": {}, "trials": [{"trial": 1, "kpis": {}, "validity": {}}],
                             "stages": [], "validity": {}, "response_sample": {}}],
                "verdict": {"metric": "max_rps_within_slo", "leader": null, "margin_pct": 0.0,
                            "conclusive": false, "note": "..."}}],
 "validity": {"ok": true, "warnings": []}}
```

### 11.2 `timeseries.json`

```jsonc
{"schema_version": 1, "run_id": "...", "benchmark": "...",
 "series": [{"scenario": "...", "candidate": "...", "trial": 1, "interval_s": 2, /* then the keys of series in section 10 */}]}
```

### 11.3 `results/index.json`

```jsonc
{"schema_version": 1,
 "benchmarks": [{"slug": "...", "title": "...", "summary": "...", "question": "...", "tags": [],
                 "path": "benchmarks/<slug>", "spec": "specs/<slug>.md",
                 "candidates": [{"name": "...", "display_name": "...", "color": "..."}],
                 "latest_run": null,
                 "runs": [{"run_id": "...", "started_at": "...", "path": "benchmarks/<slug>/results/<run_id>",
                           "environment": {"provider": "gcp", "region": "...", "zone": "...", "provisioning": "spot",
                                           "sut_machine_type": "...", "loadgen_machine_type": "..."},
                           "trials": 1, "valid": true, "warnings": 0,
                           "headline": [{"scenario": "...", "title": "...", "metric": "max_rps_within_slo",
                                         "values": {"<candidate>": 0.0}, "leader": null,
                                         "margin_pct": 0.0, "conclusive": false}]}]}]}
```

Benchmarks sorted by slug, runs newest first. A benchmark with no run is listed
with `"runs": []`.

## 12. Reports, READMEs and the site

- `report.md` of a run: headline table per scenario, verdict in plain words,
  stage table, charts, environment, parity matrix, warnings, how to reproduce.
- Generated blocks in hand-written files sit between
  `<!-- perfbench:begin NAME -->` and `<!-- perfbench:end NAME -->`; the
  generator replaces only what is between them. Root `README.md`: `catalog`.
  `benchmarks/<slug>/README.md`: `results`.
- Charts are SVG written by `helpers/reporting/charts_svg.py` with the standard
  library only; readable on GitHub in light and dark mode.
- The site: `python3 -m helpers.reporting.site_builder --root <repo> --out _site`.
  Pages: `index.html` (catalog), `b/<slug>/index.html` (one benchmark: headline,
  charts with a shared crosshair for throughput, latency, CPU and memory,
  candidate toggles, run picker, stage table, environment, parity, warnings, the
  rendered spec), `methodology.html`. Data is copied to
  `data/<slug>/<run_id>/`. Every link is relative, so the site works under any
  base path and from `python3 -m http.server`. Apache ECharts is vendored under
  `helpers/reporting/assets/vendor/` with its version, source and SHA-256
  recorded; nothing is loaded from a CDN.
- With no registered run the site and the READMEs say so. They never show
  sample, synthetic or local numbers as results.
- Wording: a candidate is called faster only where the verdict is conclusive.

## 13. Runner CLI

```text
./bench validate [<slug> | --all] [--no-terraform]
./bench plan <slug> [--trials N] [--profile P] [--on-demand]     no cloud calls: units, duration, cost estimate
./bench run <slug> [--local] [--profile full|smoke] [--trials N] [--spot | --on-demand]
                   [--infra] [--run] [--destroy] [--report]      phases; none given = all of them
                   [--project ID] [--region R] [--zones a,b] [--budget-usd X]
                   [--scenario S]... [--candidate C]... [--keep-infra] [--allow-dirty]
                   [--no-commit] [--push] [--yes] [-v]
./bench destroy [<run_id> | --all] [--yes]                       Terraform destroy, then the cleanup audit
./bench sweep [--project ID] [--yes]                             find (and with --yes delete) leftovers of any run
./bench collect <run_id> [--from-disk] [--no-commit] [--push]  fetch results from bus or local collected/ cache
./bench report [<slug>] [--run RUN_ID] [--check]
./bench site [--out _site] [--root .] [--serve]
./bench pricing update
./bench new <slug>                                               scaffold a benchmark and its spec
./run_benchmark.sh <slug> [...]                                  same as ./bench run
```

- `.env` (git-ignored; `.env.example` tracked) MAY set `GCP_PROJECT`,
  `GCP_REGION`, `GCP_ZONES`, `BENCH_BUDGET_USD`, `BENCH_PROVISIONING`.
  Precedence: flag, then environment, then `.env`. With no project the runner asks.
- Before anything is created in the cloud, the runner prints project, region,
  machines, provisioning, time limit and estimated cost (including a stated
  300 s boot/build allowance, matching `./bench plan`), and waits for `yes`
  (`--yes` skips the question, not the printout).
- A gcp run refuses to start unless a local smoke run of the same benchmark and
  helpers content has passed (recorded in `.bench_work/smoke/<slug>.json`) and
  the git tree is clean (`--allow-dirty` runs anyway but never registers).
- Full lifecycle: validate, preflight, provision, upload, supervise, download
  all raw unit files named by trial markers into `collected/`, **pre-destroy
  diagnostics (`logs/`, `status/`, `heartbeat/`, `hosts/`, `control/`, `sut/`
  saved under `.bench_work/runs/<run_id>/bus/`, plus serial console output to
  `logs/serial-<role>.log` for hosts without a heartbeat) and destroy (always:
  on success, failure, Ctrl-C, SIGTERM and SIGHUP; further signals during
  destroy are ignored with a notice, and `terraform destroy` runs in its own
  process session so terminal signals cannot abort it)**, cleanup audit, normalize (also usable
  from disk via `./bench collect <run_id>`), register, report, commit.
  `--keep-infra` skips the destroy and says so loudly.
- Terraform output is hidden unless `-v`; full logs are in
  `.bench_work/runs/<run_id>/logs/`.
- Exit codes: 0 success, 1 failure, 2 validation error, 3 leftovers found.
- `--no-commit` leaves the files uncommitted. Otherwise one commit holds exactly
  the new run folder, `latest.json`, `results/index.json` and the two README
  blocks; nothing else is ever staged. `--push` pushes the current branch;
  without it nothing is pushed.
- `--profile` defaults to `smoke` when `--local` is given, and `full` otherwise.
- Local runs write to `.bench_work/runs/<run_id>/out/` and are never registered.

## 14. GCP provider

### 14.1 Rules

- **No inbound access.** Hosts have no external address; the network has no
  ingress rule from outside it; no SSH, no IAP. OS Login is enabled in metadata.
  Egress goes through Cloud NAT. Private Google Access is on.
- Between hosts only what the benchmark needs: `loadgen` to `sut` on the SUT
  port and the two exporter ports; `sut` and `loadgen` to `dependency` on the
  service ports and the node exporter port.
- One network, subnet, router, NAT, bucket, service account and set of machines
  **per run**, all created and destroyed by Terraform, all in one zone.
- The service account can read and write its own bucket and nothing else.
- Spot by default (`--on-demand` for standard). Every machine has a hard
  `max_run_duration` of 5400 s with termination action `DELETE`.
- The bucket has a lifecycle rule that deletes objects after two days.
- Names: `perfbench-<run_id>-<suffix>`; the service account id is `pb-<run_id>`
  and its description starts with `perfbench run `. Labels where the resource
  type has them: `perfbench=true`, `perfbench-run=<run_id>`, `perfbench-benchmark=<slug>`.
- Terraform state is local, in `.bench_work/runs/<run_id>/tf/`, next to a copy of
  the Terraform files of that run.
- No project id, bucket name, account or other identifier is ever written to a
  tracked file.
- Terraform uses Application Default Credentials through the provider's own
  discovery (the runner never sets `GOOGLE_OAUTH_ACCESS_TOKEN`, so caller
  `GOOGLE_APPLICATION_CREDENTIALS` or `gcloud auth application-default login`
  works unchanged). Preflight proves those ADC credentials before confirmation
  with read-only calls to the Compute (`regions.get`) and Storage
  (`buckets.list` with `maxResults=1`) endpoints.

### 14.2 Placement, preemption, budget

- Zones: `--zones`, else every zone of the region that offers all machine types.
  Capacity errors move on to the next zone and keep cycling, with one log line
  per attempt. Terraform waits 20 s after SA/IAM binding (`hashicorp/time`)
  before creating instances, and transient IAM propagation / 5xx errors retry
  up to 3 times (20 s apart) in the same zone. Errors that waiting cannot fix
  (permission, quota, policy, bad request) stop at once with the provider's
  message.
- Preemption: see 7.3. The runner notices a missing or terminated machine, or a
  heartbeat older than five minutes, replaces all hosts, and counts it in
  `environment.preemptions`.
- Budget: elapsed machine time x list price is checked against `--budget-usd`
  (`BENCH_BUDGET_USD`, default 5); crossing it stops and destroys. The time
  limit of the run (`limits.run_timeout_s`) applies as well, always.

### 14.3 Cleanup

`destroy` is idempotent and safe to call at any time; `terraform destroy` runs
in an isolated process session (`start_new_session=True`) so terminal signals
cannot abort teardown. After it, the **cleanup audit** lists what is left of the
run; when confirmed (`assume_yes=True`, including automatic teardown and
`./bench destroy --yes`) and verified run-scoped leftovers remain, `destroy`
automatically runs a run-scoped fallback `sweep` and re-audits to verify 0
remain, logging an INFO confirmation line when the final audit is clean. `sweep`
does the same for every run.

A resource counts as ours only when **both** hold: its name starts with
`perfbench-` (or it is a service account whose id starts with `pb-`), **and** it
carries the label `perfbench=true` or, for types without labels, a description
that starts with `perfbench run `. Nothing else is ever listed for deletion,
whatever its name. Deleting anything outside Terraform needs `--yes`.

### 14.4 Pricing

`helpers/infra/pricing/gcp-<YYYY-MM-DD>.json`, written by `./bench pricing update`
from the public Google Cloud pricing pages, with the source URLs and capture
time inside. The newest file is used; every cost shown names its date and its
basis. A machine type that is not in the snapshot gives `null` costs and a
warning, never a guess.

### 14.5 Facts checked on 2026-12-03

- `c4-standard-4` is 4 vCPU / 15 GB and `c4-standard-16` is 16 vCPU / 60 GB;
  both exist in `us-central1-a`, `-b`, `-c` and `-f` (`gcloud compute machine-types list`).
- Image family `ubuntu-2404-lts-amd64` of project `ubuntu-os-cloud` resolved to
  `ubuntu-2404-noble-amd64-v20261130`, with the `GVNIC` and `UEFI_COMPATIBLE` features.
- Proven in a live run of the owner's sibling benchmark repository on a Spot
  `c4-standard-16`: boot disk type `hyperdisk-balanced`, `nic_type = GVNIC`,
  scheduling with `provisioning_model = SPOT`, `preemptible = true`,
  `automatic_restart = false`, `on_host_maintenance = TERMINATE`,
  `instance_termination_action = DELETE` and `max_run_duration`, a shielded
  instance, metadata `enable-oslogin = TRUE`, no external address, a custom
  network with Cloud NAT. That project enforces `compute.requireOsLogin` and has
  no `default` network.
- In that project the regional quota `PREEMPTIBLE_CPUS` is 0 and `CPUS` is 200,
  and the Spot machine above still ran, so preflight MUST NOT treat a zero
  `PREEMPTIBLE_CPUS` as a blocker.
- Startup scripts run with `HOME` unset: the bootstrap script sets `HOME=/root`.
- Checked on 2026-12-04: plain Google Cloud API endpoints (`compute`, `storage`,
  `iam` — used by Terraform and the GCS bus) reject user login tokens from
  `gcloud auth print-access-token` with HTTP 401 `ACCESS_TOKEN_TYPE_UNSUPPORTED`,
  whereas Application Default Credentials (`gcloud auth application-default
  print-access-token`) succeed (HTTP 200). `gcloud auth login` covers the
  `gcloud` CLI calls (preflight, cleanup audit, serial console), and
  `gcloud auth application-default login` is required for Terraform and the
  runner's GCS bus.

## 15. `./bench validate`

Every check has a stable id and prints `PASS`, `WARN` or `FAIL` with the file
and what to do. Any `FAIL` exits 2.

Manifest and scenarios parse and match section 3; slug equals directory;
candidate sources exist; images are pinned; base images are pinned; parity is
complete; conformance covers every scenario request; the smoke profile exists
and is short; stage durations fit; `specs/<slug>.md` exists and has every
heading of `specs/TEMPLATE.md`; `benchmarks/<slug>/README.md` exists and has the
`results` block; machine types are in the pricing snapshot (WARN); the Terraform
of the topology passes `terraform validate` (skipped with a notice when
Terraform is missing or with `--no-terraform`).

## 16. Conventions

- Python 3.10+. `helpers/common`, `helpers/agent`, `helpers/telemetry` and
  `helpers/load/drivers.py` use the standard library only: they run on bare
  hosts. The runner MAY use PyYAML. The site build MAY use `markdown`. Tests use
  pytest. `pyproject.toml` declares all of it (extras `site`, `dev`).
- `from __future__ import annotations`, type hints, dataclasses for records.
  Modules stay under about 400 lines.
- Failures the user can act on raise `BenchError(message, hint=...)`; the CLI
  prints `error:` and `hint:` lines, never a traceback (except with `-v`).
- Subprocesses go through `helpers.common.proc.run`, always with a timeout, with
  output captured to the run log.
- Unit tests need no network and no container runtime and finish in under a
  minute. Tests that need a runtime carry `@pytest.mark.container`.
- Shell: `set -euo pipefail`, a `--help`, no bashisms beyond bash 4.
- Rust: toolchain pinned in the Dockerfile, `Cargo.lock` committed, clippy clean.
- Terraform: `terraform fmt`, provider pinned, lock file committed, no defaults
  for project or bucket.
- Generated files are deterministic: sorted where order has no meaning, no
  generation time, stable number formatting.

## 17. Saying what was verified

Every document and report states behaviour at the level it was actually seen:
*exercised locally*, *exercised in CI*, *exercised on GCP (run id)*, or *not yet
exercised*. The table in section 0 is the summary. A local run proves the
pipeline works; its numbers say nothing about the candidates and are never
published.
