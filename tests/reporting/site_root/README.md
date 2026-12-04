# [SYNTHETIC] Performace Benchmark Catalog Fixture

> **SYNTHETIC ROOT:** Every benchmark, run, number, and specification in this directory tree is synthetic test data for reporting and site verification only. It is never published.

<!-- perfbench:begin catalog -->
| Benchmark | Latest Run | Environment | Max RPS within SLO | Verdict | Spec |
| --- | --- | --- | --- | --- | --- |
| [[SYNTHETIC] Key-Value Queue Throughput (No Runs)](benchmarks/synthetic-db-queue/README.md) | No cloud runs yet | — | — | — | [spec](specs/synthetic-db-queue.md) |
| [[SYNTHETIC] HTTP Echo & JSON Server Comparison](benchmarks/synthetic-http-bench/README.md) | [`20261203-140000-3333333`](benchmarks/synthetic-http-bench/results/20261203-140000-3333333/report.md) | c4-standard-4 / c4-standard-16 (us-central1, spot) | Plaintext (Synthetic): Synth Alpha (Ref): 62,000, Synth Beta (Alt): 74,500<br>JSON Serialization (Synthetic): Synth Alpha (Ref): 44,000, Synth Beta (Alt): 45,800 | Plaintext (Synthetic): Synth Beta (Alt) +20.2%<br>JSON Serialization (Synthetic): Inconclusive | [spec](specs/synthetic-http-bench.md) |
<!-- perfbench:end catalog -->
