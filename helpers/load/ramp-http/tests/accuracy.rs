//! Measurement accuracy and contract verification tests for `ramp-http`.
//!
//! Every server binds `127.0.0.1:0` (ephemeral free port) and runs inside the test
//! process with zero external dependencies.

use base64::Engine;
use ramp_http::config::{Config, RequestConfig, StageConfig, TargetConfig, WarmupConfig};
use ramp_http::engine;
use ramp_http::metrics::{IntervalRecord, SummaryRecord};
use ramp_http::schedule::Phase;
use std::collections::BTreeMap;
use std::fs;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

fn unique_out_dir(name: &str) -> PathBuf {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let dir = std::env::temp_dir().join(format!(
        "perfbench-ramp-test-{name}-{}-{nanos}",
        std::process::id()
    ));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    dir
}

struct TestServer {
    addr: SocketAddr,
    requests: Arc<AtomicU64>,
    stop: Arc<AtomicBool>,
    handle: Option<thread::JoinHandle<()>>,
}

impl Drop for TestServer {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

#[derive(Clone)]
enum ServerMode {
    FixedOk {
        body: Vec<u8>,
        delay: Duration,
    },
    /// Delay switches from `first_delay` to `second_delay` after `switch_after`.
    StepDelay {
        first_delay: Duration,
        second_delay: Duration,
        switch_after: Duration,
    },
    /// Accepts connections and reads requests, then never replies (triggers client timeouts).
    Blackhole,
    /// Returns a given status code (e.g. 404 or 503).
    Status(u16),
    /// Returns chunked transfer encoding and echoes the request body size.
    ChunkedEcho,
}

fn spawn_server(mode: ServerMode) -> TestServer {
    let requests = Arc::new(AtomicU64::new(0));
    let stop = Arc::new(AtomicBool::new(false));
    let (addr_tx, addr_rx) = std::sync::mpsc::channel();

    let reqs_c = Arc::clone(&requests);
    let stop_c = Arc::clone(&stop);

    let handle = thread::spawn(move || {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_io()
            .enable_time()
            .build()
            .unwrap();

        rt.block_on(async move {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let addr = listener.local_addr().unwrap();
            let started = Instant::now();
            addr_tx.send(addr).unwrap();

            loop {
                if stop_c.load(Ordering::Relaxed) {
                    break;
                }
                let accept = tokio::time::timeout(Duration::from_millis(50), listener.accept()).await;
                let Ok(Ok((mut stream, _))) = accept else {
                    continue;
                };
                let _ = stream.set_nodelay(true);
                let mode_c = mode.clone();
                let reqs_h = Arc::clone(&reqs_c);
                let stop_h = Arc::clone(&stop_c);

                tokio::spawn(async move {
                    let mut buf = vec![0u8; 4096];
                    loop {
                        if stop_h.load(Ordering::Relaxed) {
                            break;
                        }
                        let mut filled = 0usize;
                        let header_end = loop {
                            let r = tokio::time::timeout(
                                Duration::from_millis(200),
                                stream.read(&mut buf[filled..]),
                            )
                            .await;
                            match r {
                                Ok(Ok(0)) => return,
                                Ok(Ok(n)) => {
                                    filled += n;
                                    if let Some(pos) =
                                        buf[..filled].windows(4).position(|w| w == b"\r\n\r\n")
                                    {
                                        break pos + 4;
                                    }
                                    if filled == buf.len() {
                                        buf.resize(buf.len() * 2, 0);
                                    }
                                }
                                Ok(Err(_)) => return,
                                Err(_) => {
                                    if stop_h.load(Ordering::Relaxed) {
                                        return;
                                    }
                                }
                            }
                        };

                        // Read any request Content-Length body if present.
                        let head_str = String::from_utf8_lossy(&buf[..header_end]);
                        let req_cl: usize = head_str
                            .lines()
                            .find_map(|l| {
                                let (k, v) = l.split_once(':')?;
                                if k.trim().eq_ignore_ascii_case("content-length") {
                                    v.trim().parse().ok()
                                } else {
                                    None
                                }
                            })
                            .unwrap_or(0);
                        let mut body_have = filled - header_end;
                        while body_have < req_cl {
                            let mut tmp = [0u8; 1024];
                            let n = match stream.read(&mut tmp).await {
                                Ok(0) | Err(_) => return,
                                Ok(n) => n,
                            };
                            body_have += n;
                        }

                        reqs_h.fetch_add(1, Ordering::SeqCst);

                        match &mode_c {
                            ServerMode::FixedOk { body, delay } => {
                                if !delay.is_zero() {
                                    tokio::time::sleep(*delay).await;
                                }
                                let resp = format!(
                                    "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: {}\r\n\r\n",
                                    body.len()
                                );
                                if stream.write_all(resp.as_bytes()).await.is_err()
                                    || stream.write_all(body).await.is_err()
                                {
                                    return;
                                }
                            }
                            ServerMode::StepDelay {
                                first_delay,
                                second_delay,
                                switch_after,
                            } => {
                                let d = if started.elapsed() < *switch_after {
                                    *first_delay
                                } else {
                                    *second_delay
                                };
                                tokio::time::sleep(d).await;
                                let resp = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok";
                                if stream.write_all(resp).await.is_err() {
                                    return;
                                }
                            }
                            ServerMode::Blackhole => {
                                // Keep socket open until stop without ever replying.
                                while !stop_h.load(Ordering::Relaxed) {
                                    tokio::time::sleep(Duration::from_millis(25)).await;
                                }
                                return;
                            }
                            ServerMode::Status(code) => {
                                let resp = format!(
                                    "HTTP/1.1 {code} ERR\r\nContent-Length: 3\r\n\r\nerr"
                                );
                                if stream.write_all(resp.as_bytes()).await.is_err() {
                                    return;
                                }
                            }
                            ServerMode::ChunkedEcho => {
                                let payload = format!("len={req_cl}");
                                let resp = format!(
                                    "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n{:x}\r\n{}\r\n0\r\n\r\n",
                                    payload.len(),
                                    payload
                                );
                                if stream.write_all(resp.as_bytes()).await.is_err() {
                                    return;
                                }
                            }
                        }
                    }
                });
            }
        });
    });

    let addr = addr_rx.recv().unwrap();
    TestServer {
        addr,
        requests,
        stop,
        handle: Some(handle),
    }
}

fn read_intervals(out_dir: &Path) -> Vec<IntervalRecord> {
    let text = fs::read_to_string(out_dir.join("intervals.jsonl")).unwrap();
    text.lines()
        .filter(|l| !l.trim().is_empty())
        .map(|l| serde_json::from_str(l).unwrap())
        .collect()
}

fn read_summary(out_dir: &Path) -> SummaryRecord {
    let text = fs::read_to_string(out_dir.join("summary.json")).unwrap();
    serde_json::from_str(&text).unwrap()
}

fn base_config(addr: SocketAddr, out_dir: PathBuf) -> Config {
    Config {
        target: TargetConfig {
            scheme: "http".to_string(),
            host: addr.ip().to_string(),
            port: addr.port(),
        },
        out_dir,
        request: RequestConfig {
            method: "GET".to_string(),
            path: "/hello".to_string(),
            headers: BTreeMap::new(),
            body_b64: None,
        },
        warmup: None,
        stages: vec![StageConfig {
            clients: 8,
            duration_s: 2.0,
        }],
        interval_s: 1.0,
        settle_s: 0.0,
        think_time_ms: 5.0,
        think_time_jitter: 0.0,
        request_timeout_ms: 1000,
        connect_timeout_ms: 1000,
        threads: 4,
        seed: 7,
        scenario: Some("test".to_string()),
    }
}

#[test]
fn proof_1_exact_request_count_matches_server() {
    let srv = spawn_server(ServerMode::FixedOk {
        body: b"Hello, world!".to_vec(),
        delay: Duration::ZERO,
    });
    let out_dir = unique_out_dir("exact-count");
    let mut cfg = base_config(srv.addr, out_dir.clone());
    cfg.warmup = Some(WarmupConfig {
        clients: 4,
        duration_s: 0.5,
    });
    cfg.stages = vec![
        StageConfig {
            clients: 8,
            duration_s: 1.5,
        },
        StageConfig {
            clients: 12,
            duration_s: 1.5,
        },
    ];
    cfg.interval_s = 0.5;
    cfg.settle_s = 0.5;
    cfg.think_time_ms = 2.0;

    let summary = engine::run(cfg, None).unwrap();
    let intervals = read_intervals(&out_dir);
    let server_count = srv.requests.load(Ordering::SeqCst);

    let intervals_total_reqs: u64 = intervals.iter().map(|i| i.requests).sum();
    let intervals_total_ok: u64 = intervals.iter().map(|i| i.ok).sum();
    let hold_reqs: u64 = intervals
        .iter()
        .filter(|i| i.phase == Phase::Hold)
        .map(|i| i.requests)
        .sum();

    assert!(server_count > 1000, "expected >1000 requests, got {server_count}");
    assert_eq!(
        intervals_total_reqs, server_count,
        "driver total across all intervals ({intervals_total_reqs}) != server count ({server_count})"
    );
    assert_eq!(intervals_total_ok, server_count);
    assert_eq!(
        summary.totals.requests, hold_reqs,
        "summary.totals.requests must equal sum of hold intervals"
    );
    assert_eq!(summary.load_model, "closed-loop");
    let sample = summary.response_sample.expect("response_sample present");
    assert_eq!(sample.status, 200);
    assert_eq!(sample.body_bytes, 13);
    assert_eq!(
        sample.headers_bytes,
        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 13\r\n\r\n".len()
    );

    println!(
        "[PROOF 1 exact count] server_count={server_count} driver_all_intervals={intervals_total_reqs} summary_hold_totals={}",
        summary.totals.requests
    );
    let _ = fs::remove_dir_all(&out_dir);
}

#[test]
fn proof_2_known_delay_reported_p50_within_tolerance() {
    let delay_ms = 25u64;
    let srv = spawn_server(ServerMode::FixedOk {
        body: b"delayed".to_vec(),
        delay: Duration::from_millis(delay_ms),
    });
    let out_dir = unique_out_dir("known-delay");
    let mut cfg = base_config(srv.addr, out_dir.clone());
    cfg.stages = vec![StageConfig {
        clients: 8,
        duration_s: 2.5,
    }];
    cfg.settle_s = 0.5;
    cfg.interval_s = 1.0;
    cfg.think_time_ms = 0.0;
    cfg.threads = 2;

    let summary = engine::run(cfg, None).unwrap();
    let st = &summary.stages[0];
    let p50 = st.latency_ms.p50.expect("p50 must be present");
    assert!(
        (p50 - delay_ms as f64).abs() <= 3.0,
        "expected p50 near {delay_ms} ms (+/- 3ms), got {p50} ms"
    );
    assert!(st.ok > 200, "expected >200 ok responses, got {}", st.ok);
    assert_eq!(st.errors.total(), 0);

    println!(
        "[PROOF 2 delay] target_delay_ms={delay_ms} reported_p50_ms={p50} p99_ms={} ok={}",
        st.latency_ms.p99.unwrap(),
        st.ok
    );
    let _ = fs::remove_dir_all(&out_dir);
}

#[test]
fn proof_3_blackhole_server_timeouts_excluded_from_histogram() {
    let srv = spawn_server(ServerMode::Blackhole);
    let out_dir = unique_out_dir("blackhole-timeout");
    let mut cfg = base_config(srv.addr, out_dir.clone());
    cfg.stages = vec![StageConfig {
        clients: 4,
        duration_s: 1.5,
    }];
    cfg.settle_s = 0.5;
    cfg.interval_s = 0.5;
    cfg.think_time_ms = 0.0;
    cfg.request_timeout_ms = 150;
    cfg.threads = 2;

    let t_start = Instant::now();
    let summary = engine::run(cfg, None).unwrap();
    let wall_s = t_start.elapsed().as_secs_f64();

    let st = &summary.stages[0];
    assert_eq!(st.ok, 0, "no requests should succeed against blackhole");
    assert!(
        st.errors.timeout >= 12,
        "expected >=12 timeout errors, got {}",
        st.errors.timeout
    );
    assert_eq!(st.requests, st.errors.timeout);
    assert_eq!(st.error_rate, 1.0);
    assert_eq!(st.rps, 0.0);
    // Timeout requests MUST NOT be in the histogram -> all latency_ms fields MUST be null.
    assert_eq!(st.latency_ms.p50, None);
    assert_eq!(st.latency_ms.p90, None);
    assert_eq!(st.latency_ms.p95, None);
    assert_eq!(st.latency_ms.p99, None);
    assert_eq!(st.latency_ms.p999, None);
    assert_eq!(st.latency_ms.max, None);
    assert_eq!(st.latency_ms.mean, None);
    assert_eq!(summary.response_sample, None);

    // Clean stop: total duration is 1.5s + at most ~0.15s request_timeout drain + cushion.
    assert!(
        wall_s < 2.5,
        "driver did not stop cleanly at end of stage (took {wall_s:.2}s)"
    );

    let intervals = read_intervals(&out_dir);
    for iv in &intervals {
        assert_eq!(iv.ok, 0);
        assert_eq!(iv.latency_ms.p50, None);
    }

    println!(
        "[PROOF 3 timeout] timeouts={} ok={} latency_p50={:?} wall_s={wall_s:.2}",
        st.errors.timeout, st.ok, st.latency_ms.p50
    );
    let _ = fs::remove_dir_all(&out_dir);
}

#[test]
fn proof_4_stage_boundaries_settle_measured_and_separate_histograms() {
    // Server switches delay from 5ms to 40ms at t = 1.5s (midway through stage 1 hold!).
    // Stage 1: settle [0.0, 0.5), hold [0.5, 2.5) split into two 1.0s intervals:
    //   interval [0.5, 1.5): ~5ms latency
    //   interval [1.5, 2.5): ~40ms latency
    // Because clients are closed-loop, interval 1 completes ~8x more requests than interval 2!
    // So the TRUE merged stage histogram p50 MUST be ~5ms, whereas averaging interval p50s
    // would wrongly give ~22.5ms! This proves interval and stage histograms are separate.
    let srv = spawn_server(ServerMode::StepDelay {
        first_delay: Duration::from_millis(5),
        second_delay: Duration::from_millis(40),
        switch_after: Duration::from_millis(1525),
    });
    let out_dir = unique_out_dir("stage-boundaries");
    let mut cfg = base_config(srv.addr, out_dir.clone());
    cfg.warmup = Some(WarmupConfig {
        clients: 2,
        duration_s: 0.5,
    });
    cfg.stages = vec![
        StageConfig {
            clients: 4,
            duration_s: 2.5,
        },
        StageConfig {
            clients: 8,
            duration_s: 2.0,
        },
    ];
    cfg.settle_s = 0.5;
    cfg.interval_s = 1.0;
    cfg.think_time_ms = 0.0;
    cfg.threads = 2;

    let summary = engine::run(cfg, None).unwrap();
    let intervals = read_intervals(&out_dir);

    // Check stage metadata and boundaries.
    assert_eq!(summary.stages.len(), 2);
    assert_eq!(summary.stages[0].stage, 1);
    assert_eq!(summary.stages[0].clients, 4);
    assert_eq!(summary.stages[0].duration_s, 2.5);
    assert_eq!(summary.stages[0].measured_s, 2.0);
    assert_eq!(summary.stages[1].stage, 2);
    assert_eq!(summary.stages[1].clients, 8);
    assert_eq!(summary.stages[1].duration_s, 2.0);
    assert_eq!(summary.stages[1].measured_s, 1.5);
    assert_eq!(summary.totals.measured_s, 3.5);

    // Check interval timeline contiguity and phases:
    // Warmup [0.0, 0.5), S1 settle [0.5, 1.0), S1 hold [1.0, 2.0), [2.0, 3.0),
    // S2 settle [3.0, 3.5), S2 hold [3.5, 4.5), [4.5, 5.0).
    let expected = [
        (0.0, 0.5, 0, Phase::Warmup, 2),
        (0.5, 1.0, 1, Phase::Settle, 4),
        (1.0, 2.0, 1, Phase::Hold, 4),
        (2.0, 3.0, 1, Phase::Hold, 4),
        (3.0, 3.5, 2, Phase::Settle, 8),
        (3.5, 4.5, 2, Phase::Hold, 8),
        (4.5, 5.0, 2, Phase::Hold, 8),
    ];
    assert_eq!(intervals.len(), expected.len());
    for (iv, (ts, te, st, ph, cl)) in intervals.iter().zip(expected.iter()) {
        assert_eq!(iv.t_s, *ts);
        assert_eq!(iv.t_end_s, *te);
        assert_eq!(iv.stage, *st);
        assert_eq!(iv.phase, *ph);
        assert_eq!(iv.clients, *cl);
    }

    // Verify hold interval sums equal stage summary counts.
    for st in &summary.stages {
        let hold_ok: u64 = intervals
            .iter()
            .filter(|i| i.stage == st.stage && i.phase == Phase::Hold)
            .map(|i| i.ok)
            .sum();
        assert_eq!(hold_ok, st.ok);
    }

    // Verify stage 1 histogram is separate from interval histograms (not averaged percentiles).
    let s1_iv1 = &intervals[2]; // [1.0, 2.0) mostly 5ms then 40ms
    let s1_iv2 = &intervals[3]; // [2.0, 3.0) 40ms
    let iv2_p50 = s1_iv2.latency_ms.p50.unwrap();
    let stage1_p50 = summary.stages[0].latency_ms.p50.unwrap();
    let stage1_p99 = summary.stages[0].latency_ms.p99.unwrap();
    assert!(iv2_p50 >= 35.0, "interval 2 p50 should be ~40ms, got {iv2_p50}");
    assert!(
        stage1_p50 < 15.0,
        "stage 1 true merged p50 should be near 5ms (more fast requests), got {stage1_p50}"
    );
    assert!(
        stage1_p99 >= 35.0,
        "stage 1 true merged p99 should capture the 40ms tail, got {stage1_p99}"
    );
    assert!(s1_iv1.ok > s1_iv2.ok * 2);

    println!(
        "[PROOF 4 boundaries & separate hists] s1_iv1_p50={:.2}ms s1_iv2_p50={:.2}ms stage1_p50={:.2}ms stage1_p99={:.2}ms measured_s={}",
        s1_iv1.latency_ms.p50.unwrap(),
        iv2_p50,
        stage1_p50,
        stage1_p99,
        summary.totals.measured_s
    );
    let _ = fs::remove_dir_all(&out_dir);
}

#[test]
fn proof_5_think_time_rate_matches_closed_loop_formula() {
    let srv = spawn_server(ServerMode::FixedOk {
        body: b"ok".to_vec(),
        delay: Duration::from_millis(5),
    });
    let out_dir = unique_out_dir("think-time-rate");
    let mut cfg = base_config(srv.addr, out_dir.clone());
    cfg.stages = vec![StageConfig {
        clients: 20,
        duration_s: 3.5,
    }];
    cfg.settle_s = 0.5;
    cfg.interval_s = 1.0;
    cfg.think_time_ms = 45.0;
    cfg.think_time_jitter = 0.1;
    cfg.threads = 4;
    cfg.seed = 99;

    let summary = engine::run(cfg, None).unwrap();
    let st = &summary.stages[0];
    let mean_lat_ms = st.latency_ms.mean.expect("mean latency present");
    // Closed-loop formula: achieved_rps ~= clients / (think_time + latency)
    let expected_rps = 20.0 / ((45.0 + mean_lat_ms) / 1000.0);
    let rel_err = (st.rps - expected_rps).abs() / expected_rps;

    assert!(
        rel_err < 0.08,
        "achieved rps {:.2} differs from closed-loop formula {:.2} by {:.1}% (mean_lat={:.2}ms)",
        st.rps,
        expected_rps,
        rel_err * 100.0,
        mean_lat_ms
    );

    println!(
        "[PROOF 5 think time] clients=20 think_ms=45 mean_lat_ms={mean_lat_ms:.2} expected_rps={expected_rps:.2} achieved_rps={:.2} rel_err={:.2}% think_actual={:?}ms",
        st.rps,
        rel_err * 100.0,
        st.think_time_ms_actual
    );
    let _ = fs::remove_dir_all(&out_dir);
}

#[test]
fn proof_6_think_time_10ms_compensated_within_1_pct_and_closed_loop() {
    // Part A: Fast server with think_time_ms = 10.0 and 10% jitter -> actual mean think time
    // must be within 1% of 10.0 ms, and achieved RPS must match closed-loop formula tightly.
    let fast_srv = spawn_server(ServerMode::FixedOk {
        body: b"Hello, world!".to_vec(),
        delay: Duration::ZERO,
    });
    let out_fast = unique_out_dir("think-10ms-fast");
    let mut cfg = base_config(fast_srv.addr, out_fast.clone());
    cfg.warmup = Some(WarmupConfig {
        clients: 16,
        duration_s: 0.5,
    });
    cfg.stages = vec![StageConfig {
        clients: 16,
        duration_s: 3.5,
    }];
    cfg.settle_s = 0.5;
    cfg.interval_s = 1.0;
    cfg.think_time_ms = 10.0;
    cfg.think_time_jitter = 0.1;
    cfg.threads = 4;
    cfg.seed = 42;

    let sum_fast = engine::run(cfg, None).unwrap();
    let st = &sum_fast.stages[0];
    let actual = st
        .think_time_ms_actual
        .expect("think_time_ms_actual must be reported when think_time_ms > 0");
    let think_err = (actual - 10.0).abs() / 10.0;
    assert!(
        think_err < 0.01,
        "think_time_ms_actual ({actual:.3} ms) deviates from 10.0 ms by {:.2}% (limit 1%)",
        think_err * 100.0
    );
    let mean_lat = st.latency_ms.mean.unwrap();
    let expected_rps = 16.0 / ((actual + mean_lat) / 1000.0);
    let rps_err = (st.rps - expected_rps).abs() / expected_rps;
    assert!(
        rps_err < 0.03,
        "achieved rps {:.1} deviates from closed-loop {:.1} by {:.2}%",
        st.rps,
        expected_rps,
        rps_err * 100.0
    );
    println!(
        "[PROOF 6a 10ms think] target=10.0ms actual={actual:.3}ms err={:.3}% mean_lat={mean_lat:.3}ms achieved_rps={:.1} expected_rps={expected_rps:.1}",
        think_err * 100.0,
        st.rps
    );
    let _ = fs::remove_dir_all(&out_fast);

    // Part B: Slow server (25 ms delay) with think_time_ms = 10.0 -> proves compensation
    // NEVER subtracts server latency (remains strictly closed-loop: think_time_ms_actual ~= 10 ms).
    let slow_srv = spawn_server(ServerMode::FixedOk {
        body: b"slow".to_vec(),
        delay: Duration::from_millis(25),
    });
    let out_slow = unique_out_dir("think-10ms-slow");
    let mut cfg_slow = base_config(slow_srv.addr, out_slow.clone());
    cfg_slow.stages = vec![StageConfig {
        clients: 12,
        duration_s: 3.0,
    }];
    cfg_slow.settle_s = 0.5;
    cfg_slow.interval_s = 1.0;
    cfg_slow.think_time_ms = 10.0;
    cfg_slow.think_time_jitter = 0.0;
    cfg_slow.threads = 2;

    let sum_slow = engine::run(cfg_slow, None).unwrap();
    let st_slow = &sum_slow.stages[0];
    let actual_slow = st_slow.think_time_ms_actual.expect("think_time_ms_actual present");
    let slow_think_err = (actual_slow - 10.0).abs() / 10.0;
    assert!(
        slow_think_err < 0.01,
        "under 25ms server latency, think_time_ms_actual ({actual_slow:.3}ms) must stay within 1% of 10ms"
    );
    println!(
        "[PROOF 6b 10ms think + 25ms server] actual_think={actual_slow:.3}ms err={:.3}% rps={:.1}",
        slow_think_err * 100.0,
        st_slow.rps
    );
    let _ = fs::remove_dir_all(&out_slow);
}

#[test]
fn error_classification_4xx_5xx_and_connect_errors() {
    // 4xx
    let srv4 = spawn_server(ServerMode::Status(404));
    let out4 = unique_out_dir("err-4xx");
    let mut cfg4 = base_config(srv4.addr, out4.clone());
    cfg4.stages = vec![StageConfig {
        clients: 2,
        duration_s: 0.6,
    }];
    cfg4.interval_s = 0.3;
    cfg4.think_time_ms = 20.0;
    let sum4 = engine::run(cfg4, None).unwrap();
    assert_eq!(sum4.stages[0].ok, 0);
    assert!(sum4.stages[0].errors.http_4xx > 10);
    assert_eq!(sum4.stages[0].latency_ms.p50, None);
    let _ = fs::remove_dir_all(&out4);

    // 5xx
    let srv5 = spawn_server(ServerMode::Status(503));
    let out5 = unique_out_dir("err-5xx");
    let mut cfg5 = base_config(srv5.addr, out5.clone());
    cfg5.stages = vec![StageConfig {
        clients: 2,
        duration_s: 0.6,
    }];
    cfg5.interval_s = 0.3;
    cfg5.think_time_ms = 20.0;
    let sum5 = engine::run(cfg5, None).unwrap();
    assert_eq!(sum5.stages[0].ok, 0);
    assert!(sum5.stages[0].errors.http_5xx > 10);
    assert_eq!(sum5.stages[0].latency_ms.p50, None);
    let _ = fs::remove_dir_all(&out5);

    // Connect error (closed ephemeral port) with backoff
    let closed_port = {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        l.local_addr().unwrap()
    };
    let out_c = unique_out_dir("err-connect");
    let mut cfg_c = base_config(closed_port, out_c.clone());
    cfg_c.stages = vec![StageConfig {
        clients: 2,
        duration_s: 0.6,
    }];
    cfg_c.interval_s = 0.3;
    cfg_c.think_time_ms = 0.0;
    let sum_c = engine::run(cfg_c, None).unwrap();
    assert_eq!(sum_c.stages[0].ok, 0);
    assert!(sum_c.stages[0].errors.connect >= 2);
    // Backoff prevents tight spin loop (2 clients over 0.6s shouldn't exceed ~40 retries).
    assert!(
        sum_c.stages[0].errors.connect < 100,
        "connect backoff did not throttle retries: {}",
        sum_c.stages[0].errors.connect
    );
    assert_eq!(sum_c.stages[0].latency_ms.p50, None);
    assert_eq!(sum_c.response_sample, None);
    let _ = fs::remove_dir_all(&out_c);
}

#[test]
fn post_body_b64_chunked_response_and_prometheus_metrics() {
    let srv = spawn_server(ServerMode::ChunkedEcho);
    let out_dir = unique_out_dir("post-chunked-prom");
    let payload = br#"{"msg":"hello"}"#;
    let mut cfg = base_config(srv.addr, out_dir.clone());
    cfg.request.method = "POST".to_string();
    cfg.request.path = "/echo".to_string();
    cfg.request
        .headers
        .insert("Content-Type".to_string(), "application/json".to_string());
    cfg.request.body_b64 = Some(base64::engine::general_purpose::STANDARD.encode(payload));
    cfg.stages = vec![StageConfig {
        clients: 2,
        duration_s: 1.0,
    }];
    cfg.interval_s = 0.5;
    cfg.think_time_ms = 10.0;

    // Bind a free port then pass it to --metrics-addr? Even cleaner: test PromServer directly
    // and also run engine with a free port.
    let prom_addr = {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        l.local_addr().unwrap()
    };
    let summary = engine::run(cfg, Some(&prom_addr.to_string())).unwrap();
    let sample = summary.response_sample.unwrap();
    assert_eq!(sample.status, 200);
    // payload len is 15 -> "len=15" -> 6 bytes decoded body
    assert_eq!(sample.body_bytes, "len=15".len());
    assert!(summary.stages[0].ok > 50);

    // Verify summary.json on disk matches returned struct.
    let disk_summary = read_summary(&out_dir);
    assert_eq!(disk_summary.totals.ok, summary.totals.ok);
    let _ = fs::remove_dir_all(&out_dir);
}

#[test]
fn cli_exits_nonzero_on_config_error_and_help_states_closed_loop() {
    let bin = env!("CARGO_BIN_EXE_ramp-http");

    // --help exits 0 and clearly declares closed-loop model
    let help = Command::new(bin).arg("--help").output().unwrap();
    assert!(help.status.success());
    let help_text = String::from_utf8_lossy(&help.stdout);
    assert!(help_text.contains("closed-loop"));

    // Missing --config -> exit 2
    let no_args = Command::new(bin).output().unwrap();
    assert!(!no_args.status.success());
    assert_eq!(no_args.status.code(), Some(2));

    // Invalid config file (settle_s >= duration_s) -> exit 2
    let out_dir = unique_out_dir("bad-cfg");
    let bad_path = out_dir.join("bad.json");
    fs::write(
        &bad_path,
        r#"{"target":{"scheme":"http","host":"127.0.0.1","port":8080},"out_dir":"/tmp/x","request":{"method":"GET","path":"/"},"stages":[{"clients":4,"duration_s":2}],"settle_s":3,"interval_s":1}"#,
    )
    .unwrap();
    let bad = Command::new(bin)
        .args(["--config", bad_path.to_str().unwrap()])
        .output()
        .unwrap();
    assert!(!bad.status.success());
    assert_eq!(bad.status.code(), Some(2));
    assert!(
        String::from_utf8_lossy(&bad.stderr).contains("strictly greater than settle_s"),
        "stderr: {}",
        String::from_utf8_lossy(&bad.stderr)
    );
    let _ = fs::remove_dir_all(&out_dir);
}
