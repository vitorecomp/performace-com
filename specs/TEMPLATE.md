# <Benchmark title>

<!-- Copy this template to specs/<slug>.md (or run ./bench new <slug>). Keep all ten `##` headings in this order; `./bench validate` checks for them. -->

## Question

State in one or two sentences what this benchmark compares and what question it answers, including any reference or inspiration. State what is out of scope.

## Candidates

List each candidate with its exact pinned language, framework, base image or digest, build flags, and runtime settings, matching `benchmark.yaml` and the lock files. Note any newer upstream versions available when authored and why you kept or moved from them.

## Workload

Describe each scenario in `workload/scenarios.yaml`: load driver, requests and expected responses, think time, warm-up, stage ramp, SLO thresholds, and the `smoke` profile. Record each candidate's response headers and sizes, and note if the ramp is provisional until a GCP run calibrates it.

## Fairness

Explain how candidates are held to the same work and mirror the `parity` rows in `benchmark.yaml` (`build`, `concurrency`, `resources`, `workload`, `tuning`). Call out any unavoidable difference between candidates and why it is fair.

## Environment

Specify the topology (`vm-pair` or `vm-tier`), architecture, GCP machine types (`sut`, `loadgen`, and `dependency` if used), execution mode (`container` or `native`), container CPU/memory limits, and default region and provisioning. Note any shared host tuning or dependency reset step.

## Metrics and verdict

State the headline metric (`max_rps_within_slo`), the SLO thresholds, the secondary metrics collected, and the verdict and saturation rules from `specs/PLATFORM.md` section 10. Note that a single trial measures no run-to-run variation.

## How it was built

Record a factual log of decisions made while building the benchmark: what you tried, what failed, what you changed for parity or limits, and what you verified. Keep local timing notes out of published results.

## Verification status

State what has actually been exercised (*not yet exercised*, *exercised locally*, *exercised in CI*, or *exercised on GCP* with the `run_id`), following `specs/PLATFORM.md` section 17. List the exact checks passed and what has not been run yet.

## Known limits

List caveats of the workload, load model (such as closed-loop behavior in `ramp-http`), machine setup, framework quirks, or single-trial runs that constrain how results should be read.

## Runs

Link each registered GCP run (`run_id`, date, commit, trials, provisioning, and `report.md`), or state that no GCP run has been recorded yet. Never list local or synthetic runs here.
