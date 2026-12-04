# [SYNTHETIC] HTTP Echo & JSON Server Comparison

> **SYNTHETIC FIXTURE:** Not a real benchmark specification or measurement.

## Question
Which synthetic HTTP candidate sustains higher throughput within the p99 latency SLO?

## Candidates
- `synth-alpha` (synthetic reference)
- `synth-beta` (synthetic alternative)

## Workload
Synthetic `plaintext` (`GET /hello`) and `json` (`GET /json`) closed-loop stepped ramps.

## Fairness
Both candidates receive identical synthetic resource limits (`4 CPUs, 8192 MB`) and request payloads.

## Environment
Synthetic `c4-standard-4` SUT and `c4-standard-16` loadgen fixture metadata.

## Metrics and verdict
Evaluated on `max_rps_within_slo`; inconclusive when unsaturated or margins overlap.

## How it was built
Generated deterministically for unit tests and visual verification of the GitHub Pages site.

## Verification status
Synthetic fixture only — *not yet exercised* on real infrastructure.

## Known limits
Synthetic data only; numbers do not represent any real framework or hardware.

## Runs
Tracked in `benchmarks/synthetic-http-bench/results/` inside this synthetic test root.
