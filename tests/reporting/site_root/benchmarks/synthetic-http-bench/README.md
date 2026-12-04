# [SYNTHETIC] HTTP Echo & JSON Server Comparison

> **SYNTHETIC FIXTURE:** All numbers under this directory are synthetic test data.

<!-- perfbench:begin results -->
Latest registered run: [`20261203-140000-3333333`](results/20261203-140000-3333333/report.md) · `gcp` `us-central1` (`spot`) · `3` trials

### Plaintext (Synthetic)

**Conclusive:** **Synth Beta (Alt)** was faster by **20.2%** on `max_rps_within_slo` (Synth Beta's trial minimum exceeded Synth Alpha's maximum (20.2% median margin).). Median across 3 trials.

| Candidate | Max RPS (SLO) | Peak RPS | p99 (SLO) | Error Rate | CPU (SLO) | Mem Max |
| --- | --- | --- | --- | --- | --- | --- |
| Synth Alpha (Ref) | 62,000 | 62,000 | 65.85 ms | 0.040% | 94.0% | 48.0 MB |
| Synth Beta (Alt) | 74,500 | 74,500 | 55.97 ms | 0.040% | 94.0% | 36.0 MB |

![Plaintext (Synthetic) RPS](results/20261203-140000-3333333/charts/plaintext-rps.svg)

![Plaintext (Synthetic) Latency](results/20261203-140000-3333333/charts/plaintext-latency.svg)

### JSON Serialization (Synthetic)

**Inconclusive:** Not saturated: ramp ended before candidates reached saturation. Median across 3 trials.

| Candidate | Max RPS (SLO) | Peak RPS | p99 (SLO) | Error Rate | CPU (SLO) | Mem Max |
| --- | --- | --- | --- | --- | --- | --- |
| Synth Alpha (Ref) | 44,000 | 44,000 | 30.20 ms | 0.000% | 94.0% | 48.0 MB |
| Synth Beta (Alt) | 45,800 | 45,800 | 25.67 ms | 0.000% | 94.0% | 36.0 MB |

![JSON Serialization (Synthetic) RPS](results/20261203-140000-3333333/charts/json-rps.svg)

![JSON Serialization (Synthetic) Latency](results/20261203-140000-3333333/charts/json-latency.svg)

### Registered Runs

| Run ID | Started | Trials | Valid | Warnings |
| --- | --- | --- | --- | --- |
| [`20261203-140000-3333333`](results/20261203-140000-3333333/report.md) | 2026-12-03T14:00:00Z | 3 | yes | 1 |
| [`20261202-120000-2222222`](results/20261202-120000-2222222/report.md) | 2026-12-02T12:00:00Z | 1 | yes | 0 |
| [`20261201-090000-1111111`](results/20261201-090000-1111111/report.md) | 2026-12-01T09:00:00Z | 1 | no | 2 |
<!-- perfbench:end results -->
