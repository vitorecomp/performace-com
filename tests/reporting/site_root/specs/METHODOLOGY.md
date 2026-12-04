# [SYNTHETIC] Methodology (Fixture)

> **SYNTHETIC FIXTURE:** This methodology page belongs to the synthetic test root (`tests/reporting/site_root/`) used to verify Markdown rendering and the static site generator.

## Closed-loop Stepped Ramp

Requests are driven by a fixed pool of concurrent keep-alive clients with a configured `think_time_ms` between receiving a response and sending the next request.

## Headline KPI & Verdicts

- **Headline KPI (`max_rps_within_slo`):** highest eligible stage throughput meeting `p99 <= 100 ms` and `error_rate <= 0.1%`.
- **Conclusive verdict:** requires valid, saturated runs for every candidate and either non-overlapping min/max across `>= 3` trials or `>= 10%` margin for fewer trials.
- **Single-trial runs:** a 1-trial run measures no run-to-run variation.
