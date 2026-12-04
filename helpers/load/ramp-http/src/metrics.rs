//! Per-worker HDR histogram accumulators, merging, and contract 8.2 output records.

use crate::config::Config;
use crate::http1::ResponseSample;
use crate::schedule::Phase;
use hdrhistogram::Histogram;
use serde::{Deserialize, Serialize};
use std::time::{SystemTime, UNIX_EPOCH};

const HIST_LOW_US: u64 = 1;
const HIST_HIGH_US: u64 = 60_000_000; // 60 s initial ceiling; auto-resizes if exceeded
const HIST_SIGFIGS: u8 = 3;

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct ErrorCounts {
    pub timeout: u64,
    pub connect: u64,
    pub http_4xx: u64,
    pub http_5xx: u64,
    pub other: u64,
}

impl ErrorCounts {
    pub fn total(&self) -> u64 {
        self.timeout + self.connect + self.http_4xx + self.http_5xx + self.other
    }

    pub fn add_assign(&mut self, other: &Self) {
        self.timeout += other.timeout;
        self.connect += other.connect;
        self.http_4xx += other.http_4xx;
        self.http_5xx += other.http_5xx;
        self.other += other.other;
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct LatencyMs {
    pub p50: Option<f64>,
    pub p90: Option<f64>,
    pub p95: Option<f64>,
    pub p99: Option<f64>,
    pub p999: Option<f64>,
    pub max: Option<f64>,
    pub mean: Option<f64>,
}

impl LatencyMs {
    pub fn from_histogram(hist: &Histogram<u64>) -> Self {
        if hist.is_empty() {
            return Self {
                p50: None,
                p90: None,
                p95: None,
                p99: None,
                p999: None,
                max: None,
                mean: None,
            };
        }
        Self {
            p50: Some(round_3(hist.value_at_quantile(0.50) as f64 / 1000.0)),
            p90: Some(round_3(hist.value_at_quantile(0.90) as f64 / 1000.0)),
            p95: Some(round_3(hist.value_at_quantile(0.95) as f64 / 1000.0)),
            p99: Some(round_3(hist.value_at_quantile(0.99) as f64 / 1000.0)),
            p999: Some(round_3(hist.value_at_quantile(0.999) as f64 / 1000.0)),
            max: Some(round_3(hist.max() as f64 / 1000.0)),
            mean: Some(round_3(hist.mean() / 1000.0)),
        }
    }
}

pub struct MetricsAccumulator {
    pub requests: u64,
    pub ok: u64,
    pub errors: ErrorCounts,
    pub bytes_in: u64,
    pub hist: Histogram<u64>,
    pub think_time_sum_us: u128,
    pub think_time_count: u64,
}

impl MetricsAccumulator {
    pub fn new() -> Self {
        let mut hist =
            Histogram::<u64>::new_with_bounds(HIST_LOW_US, HIST_HIGH_US, HIST_SIGFIGS)
                .expect("valid HDR histogram bounds");
        hist.auto(true);
        Self {
            requests: 0,
            ok: 0,
            errors: ErrorCounts::default(),
            bytes_in: 0,
            hist,
            think_time_sum_us: 0,
            think_time_count: 0,
        }
    }

    #[inline]
    pub fn record_think_time(&mut self, actual_us: u64) {
        self.think_time_sum_us += actual_us as u128;
        self.think_time_count += 1;
    }

    pub fn mean_think_time_ms(&self) -> Option<f64> {
        if self.think_time_count == 0 {
            None
        } else {
            let mean_us = (self.think_time_sum_us as f64) / (self.think_time_count as f64);
            Some(round_3(mean_us / 1000.0))
        }
    }

    #[inline]
    pub fn record_ok(&mut self, latency_us: u64, bytes_in: u64) {
        self.requests += 1;
        self.ok += 1;
        self.bytes_in += bytes_in;
        let _ = self.hist.record(latency_us);
    }

    #[inline]
    pub fn record_http_4xx(&mut self, bytes_in: u64) {
        self.requests += 1;
        self.errors.http_4xx += 1;
        self.bytes_in += bytes_in;
    }

    #[inline]
    pub fn record_http_5xx(&mut self, bytes_in: u64) {
        self.requests += 1;
        self.errors.http_5xx += 1;
        self.bytes_in += bytes_in;
    }

    #[inline]
    pub fn record_timeout(&mut self) {
        self.requests += 1;
        self.errors.timeout += 1;
    }

    #[inline]
    pub fn record_connect_error(&mut self) {
        self.requests += 1;
        self.errors.connect += 1;
    }

    #[inline]
    pub fn record_other_error(&mut self, bytes_in: u64) {
        self.requests += 1;
        self.errors.other += 1;
        self.bytes_in += bytes_in;
    }

    pub fn merge_from(&mut self, other: &Self) {
        self.requests += other.requests;
        self.ok += other.ok;
        self.errors.add_assign(&other.errors);
        self.bytes_in += other.bytes_in;
        self.think_time_sum_us += other.think_time_sum_us;
        self.think_time_count += other.think_time_count;
        let _ = self.hist.add(&other.hist);
    }

    pub fn take(&mut self) -> Self {
        std::mem::take(self)
    }

    pub fn reset(&mut self) {
        self.requests = 0;
        self.ok = 0;
        self.errors = ErrorCounts::default();
        self.bytes_in = 0;
        self.think_time_sum_us = 0;
        self.think_time_count = 0;
        self.hist.reset();
    }
}

impl Default for MetricsAccumulator {
    fn default() -> Self {
        Self::new()
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IntervalRecord {
    pub t_s: f64,
    pub t_end_s: f64,
    pub ts: f64,
    pub stage: usize,
    pub phase: Phase,
    pub clients: usize,
    pub requests: u64,
    pub ok: u64,
    pub errors: ErrorCounts,
    pub rps: f64,
    pub bytes_in: u64,
    pub latency_ms: LatencyMs,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StageSummary {
    pub stage: usize,
    pub clients: usize,
    pub duration_s: f64,
    pub measured_s: f64,
    pub requests: u64,
    pub ok: u64,
    pub errors: ErrorCounts,
    pub error_rate: f64,
    pub rps: f64,
    pub bytes_in: u64,
    pub latency_ms: LatencyMs,
    pub think_time_ms_actual: Option<f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TotalsSummary {
    pub requests: u64,
    pub ok: u64,
    pub errors: ErrorCounts,
    pub error_rate: f64,
    pub measured_s: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SummaryRecord {
    pub driver: String,
    pub driver_version: String,
    pub load_model: String,
    pub started_at: String,
    pub finished_at: String,
    pub load_started_ts: f64,
    pub config: Config,
    pub stages: Vec<StageSummary>,
    pub totals: TotalsSummary,
    pub response_sample: Option<ResponseSample>,
}

#[inline]
pub fn round_3(v: f64) -> f64 {
    (v * 1000.0).round() / 1000.0
}

#[inline]
pub fn round_6(v: f64) -> f64 {
    (v * 1_000_000.0).round() / 1_000_000.0
}

pub fn unix_ts_secs(t: SystemTime) -> f64 {
    let dur = t.duration_since(UNIX_EPOCH).unwrap_or_default();
    round_3(dur.as_secs_f64())
}

/// Format a `SystemTime` as UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SS.sssZ`) with zero external crates.
pub fn format_utc_rfc3339(t: SystemTime) -> String {
    let dur = t.duration_since(UNIX_EPOCH).unwrap_or_default();
    let total_secs = dur.as_secs() as i64;
    let millis = dur.subsec_millis();

    let days = total_secs.div_euclid(86_400);
    let secs_of_day = total_secs.rem_euclid(86_400);
    let hour = secs_of_day / 3600;
    let minute = (secs_of_day % 3600) / 60;
    let second = secs_of_day % 60;

    // Howard Hinnant's civil_from_days algorithm (exact proleptic Gregorian calendar).
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let mut year = (yoe as i64) + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    if month <= 2 {
        year += 1;
    }

    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}.{millis:03}Z")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn empty_histogram_produces_all_null_latencies() {
        let acc = MetricsAccumulator::new();
        let lat = LatencyMs::from_histogram(&acc.hist);
        assert_eq!(lat.p50, None);
        assert_eq!(lat.p90, None);
        assert_eq!(lat.p95, None);
        assert_eq!(lat.p99, None);
        assert_eq!(lat.p999, None);
        assert_eq!(lat.max, None);
        assert_eq!(lat.mean, None);
        let v = serde_json::to_value(lat).unwrap();
        assert!(v["p50"].is_null());
        assert!(v["p99"].is_null());
        assert!(v["mean"].is_null());
    }

    #[test]
    fn hdr_merge_preserves_true_distribution_not_average_of_percentiles() {
        // Worker A: 90 fast requests at 1 ms.
        // Worker B: 10 slow requests at 100 ms.
        // Average of p50s would be (1 + 100)/2 = 50.5 ms (WRONG!).
        // True merged p50 must be ~1 ms, and merged p95 must be ~100 ms!
        let mut a = MetricsAccumulator::new();
        for _ in 0..90 {
            a.record_ok(1_000, 100);
        }
        let mut b = MetricsAccumulator::new();
        for _ in 0..10 {
            b.record_ok(100_000, 100);
        }

        let mut merged = MetricsAccumulator::new();
        merged.merge_from(&a);
        merged.merge_from(&b);

        assert_eq!(merged.requests, 100);
        assert_eq!(merged.ok, 100);
        let lat = LatencyMs::from_histogram(&merged.hist);
        let p50 = lat.p50.unwrap();
        let p95 = lat.p95.unwrap();
        assert!((p50 - 1.0).abs() < 0.05, "merged p50 should be ~1ms, got {p50}");
        assert!((p95 - 100.0).abs() < 1.0, "merged p95 should be ~100ms, got {p95}");
    }

    #[test]
    fn errors_are_excluded_from_histogram() {
        let mut acc = MetricsAccumulator::new();
        acc.record_timeout();
        acc.record_connect_error();
        acc.record_http_4xx(50);
        acc.record_http_5xx(60);
        acc.record_other_error(0);
        assert_eq!(acc.requests, 5);
        assert_eq!(acc.ok, 0);
        assert_eq!(acc.errors.total(), 5);
        assert!(acc.hist.is_empty());
    }

    #[test]
    fn formats_utc_rfc3339_accurately() {
        // 2026-12-04T00:00:00.250Z -> let's test Unix epoch and a known leap date 2024-02-29T12:34:56.789Z
        assert_eq!(format_utc_rfc3339(UNIX_EPOCH), "1970-01-01T00:00:00.000Z");
        // 2024-02-29T12:34:56Z = 1709210096
        let t = UNIX_EPOCH + Duration::from_secs(1_709_210_096) + Duration::from_millis(789);
        assert_eq!(format_utc_rfc3339(t), "2024-02-29T12:34:56.789Z");
    }
}
