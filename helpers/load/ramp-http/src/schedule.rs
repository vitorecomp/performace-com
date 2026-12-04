//! Deterministic timeline of phases (warmup, settle, hold) and interval buckets.

use crate::config::Config;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Phase {
    Warmup,
    Settle,
    Hold,
}

#[derive(Debug, Clone)]
pub struct BucketSpec {
    pub index: usize,
    pub t_s: f64,
    pub t_end_s: f64,
    pub stage: usize,
    pub phase: Phase,
    pub clients: usize,
    pub is_stage_start: bool,
    pub prev_clients: usize,
    pub ramp_duration_s: f64,
    pub is_stage_hold_start: bool,
    pub is_stage_hold_end: bool,
}

#[derive(Debug, Clone)]
pub struct StageMeta {
    pub stage: usize,
    pub clients: usize,
    pub duration_s: f64,
    pub measured_s: f64,
}

#[derive(Debug, Clone)]
pub struct Schedule {
    pub buckets: Vec<BucketSpec>,
    pub stages: Vec<StageMeta>,
    pub total_duration_s: f64,
}

#[derive(Debug, Clone)]
struct PhaseSpan {
    stage: usize,
    phase: Phase,
    clients: usize,
    prev_clients: usize,
    ramp_duration_s: f64,
    is_stage_entry: bool,
    start_s: f64,
    end_s: f64,
}

fn round_ms(v: f64) -> f64 {
    (v * 1000.0).round() / 1000.0
}

impl Schedule {
    pub fn build(cfg: &Config) -> Self {
        let mut spans: Vec<PhaseSpan> = Vec::new();
        let mut stages: Vec<StageMeta> = Vec::with_capacity(cfg.stages.len());
        let mut cursor = 0.0_f64;
        let mut prev_clients = 0usize;

        if let Some(w) = &cfg.warmup {
            if w.duration_s > 0.0 {
                let ramp_s = if w.clients <= 16 {
                    0.0
                } else {
                    (w.duration_s * 0.25).min(1.0)
                };
                spans.push(PhaseSpan {
                    stage: 0,
                    phase: Phase::Warmup,
                    clients: w.clients,
                    prev_clients,
                    ramp_duration_s: ramp_s,
                    is_stage_entry: true,
                    start_s: cursor,
                    end_s: cursor + w.duration_s,
                });
                cursor += w.duration_s;
                prev_clients = w.clients;
            }
        }

        for (idx, st) in cfg.stages.iter().enumerate() {
            let stage_num = idx + 1;
            let measured_s = round_ms(st.duration_s - cfg.settle_s);
            stages.push(StageMeta {
                stage: stage_num,
                clients: st.clients,
                duration_s: round_ms(st.duration_s),
                measured_s,
            });

            if cfg.settle_s > 0.0 {
                spans.push(PhaseSpan {
                    stage: stage_num,
                    phase: Phase::Settle,
                    clients: st.clients,
                    prev_clients,
                    ramp_duration_s: cfg.settle_s,
                    is_stage_entry: true,
                    start_s: cursor,
                    end_s: cursor + cfg.settle_s,
                });
                cursor += cfg.settle_s;
                spans.push(PhaseSpan {
                    stage: stage_num,
                    phase: Phase::Hold,
                    clients: st.clients,
                    prev_clients: st.clients,
                    ramp_duration_s: 0.0,
                    is_stage_entry: false,
                    start_s: cursor,
                    end_s: cursor + (st.duration_s - cfg.settle_s),
                });
                cursor += st.duration_s - cfg.settle_s;
            } else {
                spans.push(PhaseSpan {
                    stage: stage_num,
                    phase: Phase::Hold,
                    clients: st.clients,
                    prev_clients,
                    ramp_duration_s: 0.0,
                    is_stage_entry: true,
                    start_s: cursor,
                    end_s: cursor + st.duration_s,
                });
                cursor += st.duration_s;
            }
            prev_clients = st.clients;
        }

        let mut buckets: Vec<BucketSpec> = Vec::new();
        let interval = cfg.interval_s;

        for span in &spans {
            let mut k = 0u64;
            loop {
                let b_start = span.start_s + (k as f64) * interval;
                if b_start >= span.end_s - 1e-6 {
                    break;
                }
                let raw_end = (span.start_s + ((k + 1) as f64) * interval).min(span.end_s);
                let is_last = (span.end_s - raw_end) < 1e-6;
                let b_end = if is_last { span.end_s } else { raw_end };
                let index = buckets.len();
                buckets.push(BucketSpec {
                    index,
                    t_s: round_ms(b_start),
                    t_end_s: round_ms(b_end),
                    stage: span.stage,
                    phase: span.phase,
                    clients: span.clients,
                    is_stage_start: span.is_stage_entry && k == 0,
                    prev_clients: span.prev_clients,
                    ramp_duration_s: if span.is_stage_entry && k == 0 {
                        span.ramp_duration_s
                    } else {
                        0.0
                    },
                    is_stage_hold_start: span.phase == Phase::Hold && k == 0,
                    is_stage_hold_end: span.phase == Phase::Hold && is_last,
                });
                if is_last {
                    break;
                }
                k += 1;
            }
        }

        Self {
            buckets,
            stages,
            total_duration_s: round_ms(cursor),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn full_profile_alignment_with_odd_settle() {
        let cfg = Config::parse_json(
            r#"{
                "target": {"scheme": "http", "host": "127.0.0.1", "port": 8080},
                "out_dir": "/tmp/out",
                "request": {"method": "GET", "path": "/hello"},
                "warmup": {"clients": 500, "duration_s": 15},
                "stages": [
                    {"clients": 500, "duration_s": 15},
                    {"clients": 1000, "duration_s": 15}
                ],
                "interval_s": 2,
                "settle_s": 3
            }"#,
        )
        .unwrap();

        let sched = Schedule::build(&cfg);
        assert_eq!(sched.total_duration_s, 45.0);
        assert_eq!(sched.stages.len(), 2);
        assert_eq!(sched.stages[0].measured_s, 12.0);
        assert_eq!(sched.stages[1].measured_s, 12.0);

        // Verify contiguity from 0 to total_duration_s.
        assert_eq!(sched.buckets.first().unwrap().t_s, 0.0);
        assert_eq!(sched.buckets.last().unwrap().t_end_s, 45.0);
        for w in sched.buckets.windows(2) {
            assert_eq!(w[0].t_end_s, w[1].t_s);
        }

        // Verify hold bucket widths sum to measured_s for each stage.
        for st in &sched.stages {
            let hold_sum: f64 = sched
                .buckets
                .iter()
                .filter(|b| b.stage == st.stage && b.phase == Phase::Hold)
                .map(|b| b.t_end_s - b.t_s)
                .sum();
            assert!((hold_sum - st.measured_s).abs() < 1e-6);
            assert_eq!(
                sched
                    .buckets
                    .iter()
                    .filter(|b| b.stage == st.stage && b.is_stage_hold_start)
                    .count(),
                1
            );
            assert_eq!(
                sched
                    .buckets
                    .iter()
                    .filter(|b| b.stage == st.stage && b.is_stage_hold_end)
                    .count(),
                1
            );
        }

        // Stage 2 entry ramps from 500 -> 1000 over settle_s = 3.0.
        let s2_entry = sched
            .buckets
            .iter()
            .find(|b| b.stage == 2 && b.is_stage_start)
            .unwrap();
        assert_eq!(s2_entry.prev_clients, 500);
        assert_eq!(s2_entry.clients, 1000);
        assert_eq!(s2_entry.ramp_duration_s, 3.0);
    }

    #[test]
    fn no_warmup_zero_settle() {
        let cfg = Config::parse_json(
            r#"{
                "target": {"scheme": "http", "host": "127.0.0.1", "port": 8080},
                "out_dir": "/tmp/out",
                "request": {"method": "GET", "path": "/"},
                "stages": [{"clients": 4, "duration_s": 2}],
                "interval_s": 1,
                "settle_s": 0
            }"#,
        )
        .unwrap();

        let sched = Schedule::build(&cfg);
        assert_eq!(sched.buckets.len(), 2);
        assert!(sched.buckets.iter().all(|b| b.phase == Phase::Hold && b.stage == 1));
        assert!(sched.buckets[0].is_stage_start);
        assert!(sched.buckets[0].is_stage_hold_start);
        assert!(sched.buckets[1].is_stage_hold_end);
        assert_eq!(sched.stages[0].measured_s, 2.0);
    }
}
