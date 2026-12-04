//! Thread-per-core closed-loop HTTP/1.1 load engine.
//!
//! Architecture:
//! - One OS worker thread per core (capped by peak client count), each running
//!   its own single-threaded Tokio `current_thread` runtime and `LocalSet`.
//! - Zero locks and zero atomic instructions on the request hot path: every
//!   client task updates thread-local `Rc<RefCell<WorkerState>>` counters and
//!   HDR histograms directly.
//! - Once per interval (and at stage `hold` end), each worker swaps its local
//!   accumulator and sends it over an `mpsc` channel to the aggregator thread,
//!   which merges HDR histograms (never averaging percentiles) and writes
//!   `intervals.jsonl` and `summary.json`.

use crate::config::Config;
use crate::http1::{build_request_bytes, send_and_read, ResponseSample};
use crate::metrics::{
    format_utc_rfc3339, round_3, round_6, unix_ts_secs, ErrorCounts, IntervalRecord, LatencyMs,
    MetricsAccumulator, StageSummary, SummaryRecord, TotalsSummary,
};
use crate::prng::SplitMix64;
use crate::prom::PromServer;
use crate::schedule::{Phase, Schedule};
use std::cell::RefCell;
use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::{BufWriter, Write};
use std::net::{SocketAddr, ToSocketAddrs};
use std::rc::Rc;
use std::sync::{mpsc, Arc};
use std::thread;
use std::time::{Duration, Instant, SystemTime};
use tokio::net::TcpStream;
use tokio::sync::watch;
use tokio::task::{JoinHandle, LocalSet};

const START_CUSHION_MS: u64 = 25;

enum WorkerMsg {
    Bucket {
        bucket_idx: usize,
        acc: MetricsAccumulator,
    },
    Stage {
        stage: usize,
        acc: MetricsAccumulator,
    },
    Sample(ResponseSample),
}

struct WorkerState {
    in_hold: bool,
    stop_issuing: bool,
    interval: MetricsAccumulator,
    stage: MetricsAccumulator,
    sample_sent: bool,
}

impl WorkerState {
    fn new() -> Self {
        Self {
            in_hold: false,
            stop_issuing: false,
            interval: MetricsAccumulator::new(),
            stage: MetricsAccumulator::new(),
            sample_sent: false,
        }
    }
}

struct ClientHandle {
    stop_tx: watch::Sender<bool>,
    join: JoinHandle<()>,
}

struct ClientConfig {
    addr: SocketAddr,
    req_bytes: Rc<[u8]>,
    is_head: bool,
    think_time_ms: f64,
    think_time_jitter: f64,
    request_timeout: Duration,
    connect_timeout: Duration,
    seed: u64,
}

pub fn resolve_target(host: &str, port: u16) -> Result<SocketAddr, String> {
    let addrs: Vec<SocketAddr> = (host, port)
        .to_socket_addrs()
        .map_err(|e| format!("failed to resolve target '{host}:{port}': {e}"))?
        .collect();
    if addrs.is_empty() {
        return Err(format!("target '{host}:{port}' resolved to no addresses"));
    }
    // Prefer IPv4 when both IPv4 and IPv6 exist (consistent with local 127.0.0.1 and GCP VPCs).
    Ok(addrs
        .iter()
        .copied()
        .find(|a| a.is_ipv4())
        .unwrap_or(addrs[0]))
}

pub fn run(config: Config, metrics_addr: Option<&str>) -> Result<SummaryRecord, String> {
    config.validate()?;
    let addr = resolve_target(&config.target.host, config.target.port)?;
    let body = config.decoded_body()?;
    let req_bytes = Arc::<[u8]>::from(build_request_bytes(&config.target, &config.request, &body));
    let is_head = config.request.method.eq_ignore_ascii_case("HEAD");

    fs::create_dir_all(&config.out_dir).map_err(|e| {
        format!(
            "failed to create out_dir '{}': {e}",
            config.out_dir.display()
        )
    })?;

    let schedule = Arc::new(Schedule::build(&config));
    let max_clients = schedule
        .buckets
        .iter()
        .map(|b| b.clients)
        .max()
        .unwrap_or(1);
    let num_threads = config.effective_threads().min(max_clients).max(1);

    let prom = match metrics_addr {
        Some(bind) => Some(PromServer::start(bind)?),
        None => None,
    };

    let intervals_tmp = config.out_dir.join("intervals.jsonl.tmp");
    let intervals_final = config.out_dir.join("intervals.jsonl");
    let summary_tmp = config.out_dir.join("summary.json.tmp");
    let summary_final = config.out_dir.join("summary.json");

    let intervals_file = File::create(&intervals_tmp).map_err(|e| {
        format!(
            "failed to create '{}': {e}",
            intervals_tmp.display()
        )
    })?;
    let mut intervals_writer = BufWriter::new(intervals_file);

    let cushion = Duration::from_millis(START_CUSHION_MS);
    let t0 = Instant::now() + cushion;
    let load_started_sys = SystemTime::now() + cushion;
    let load_started_ts = unix_ts_secs(load_started_sys);
    let started_at = format_utc_rfc3339(load_started_sys);

    let (tx, rx) = mpsc::channel::<WorkerMsg>();
    let cfg_arc = Arc::new(config.clone());

    let mut worker_handles = Vec::with_capacity(num_threads);
    for tid in 0..num_threads {
        let tx_w = tx.clone();
        let sched_w = Arc::clone(&schedule);
        let req_w = Arc::clone(&req_bytes);
        let cfg_w = Arc::clone(&cfg_arc);

        let handle = thread::Builder::new()
            .name(format!("ramp-worker-{tid}"))
            .spawn(move || {
                run_worker(
                    tid,
                    num_threads,
                    addr,
                    req_w,
                    is_head,
                    cfg_w,
                    sched_w,
                    t0,
                    tx_w,
                )
            })
            .map_err(|e| format!("failed to spawn worker thread {tid}: {e}"))?;
        worker_handles.push(handle);
    }
    drop(tx);

    // Aggregator loop on main thread (off hot path).
    let num_buckets = schedule.buckets.len();
    let num_stages = schedule.stages.len();

    let mut bucket_slots: Vec<(usize, MetricsAccumulator)> = (0..num_buckets)
        .map(|_| (0usize, MetricsAccumulator::new()))
        .collect();
    let mut stage_slots: Vec<(usize, MetricsAccumulator)> = (0..num_stages)
        .map(|_| (0usize, MetricsAccumulator::new()))
        .collect();
    let mut next_bucket_to_emit = 0usize;
    let mut response_sample: Option<ResponseSample> = None;

    let mut cum_requests = 0u64;
    let mut cum_ok = 0u64;
    let mut cum_errors = ErrorCounts::default();
    let mut cum_bytes_in = 0u64;

    while let Ok(msg) = rx.recv() {
        match msg {
            WorkerMsg::Sample(s) => {
                if response_sample.is_none() {
                    response_sample = Some(s);
                }
            }
            WorkerMsg::Bucket { bucket_idx, acc } => {
                let (cnt, slot) = &mut bucket_slots[bucket_idx];
                slot.merge_from(&acc);
                *cnt += 1;

                while next_bucket_to_emit < num_buckets
                    && bucket_slots[next_bucket_to_emit].0 == num_threads
                {
                    let spec = &schedule.buckets[next_bucket_to_emit];
                    let merged = bucket_slots[next_bucket_to_emit].1.take();
                    let width_s = spec.t_end_s - spec.t_s;
                    let rps = if width_s > 0.0 {
                        round_3(merged.ok as f64 / width_s)
                    } else {
                        0.0
                    };
                    let rec = IntervalRecord {
                        t_s: spec.t_s,
                        t_end_s: spec.t_end_s,
                        ts: round_3(load_started_ts + spec.t_s),
                        stage: spec.stage,
                        phase: spec.phase,
                        clients: spec.clients,
                        requests: merged.requests,
                        ok: merged.ok,
                        errors: merged.errors,
                        rps,
                        bytes_in: merged.bytes_in,
                        latency_ms: LatencyMs::from_histogram(&merged.hist),
                    };

                    cum_requests += rec.requests;
                    cum_ok += rec.ok;
                    cum_errors.add_assign(&rec.errors);
                    cum_bytes_in += rec.bytes_in;
                    if let Some(ref p) = prom {
                        p.update(&rec, cum_requests, cum_ok, &cum_errors, cum_bytes_in);
                    }

                    serde_json::to_writer(&mut intervals_writer, &rec)
                        .map_err(|e| format!("failed to serialize interval record: {e}"))?;
                    intervals_writer
                        .write_all(b"\n")
                        .map_err(|e| format!("failed to write newline to intervals.jsonl: {e}"))?;
                    intervals_writer
                        .flush()
                        .map_err(|e| format!("failed to flush intervals.jsonl: {e}"))?;

                    next_bucket_to_emit += 1;
                }
            }
            WorkerMsg::Stage { stage, acc } => {
                if stage >= 1 && stage <= num_stages {
                    let (cnt, slot) = &mut stage_slots[stage - 1];
                    slot.merge_from(&acc);
                    *cnt += 1;
                }
            }
        }
    }

    for (tid, h) in worker_handles.into_iter().enumerate() {
        match h.join() {
            Ok(Ok(())) => {}
            Ok(Err(e)) => return Err(format!("worker {tid} failed: {e}")),
            Err(_) => return Err(format!("worker {tid} panicked")),
        }
    }

    if let Some(p) = prom {
        p.stop();
    }

    intervals_writer
        .flush()
        .map_err(|e| format!("failed to flush intervals.jsonl: {e}"))?;
    drop(intervals_writer);
    fs::rename(&intervals_tmp, &intervals_final).map_err(|e| {
        format!(
            "failed to finalize '{}': {e}",
            intervals_final.display()
        )
    })?;

    let finished_at = format_utc_rfc3339(SystemTime::now());

    // Build stage summaries and totals from the dedicated per-stage HDR histograms.
    let mut stage_summaries = Vec::with_capacity(num_stages);
    let mut total_requests = 0u64;
    let mut total_ok = 0u64;
    let mut total_errors = ErrorCounts::default();
    let mut total_measured_s = 0.0_f64;

    for (idx, meta) in schedule.stages.iter().enumerate() {
        let (_, merged) = &stage_slots[idx];
        let err_total = merged.errors.total();
        let error_rate = if merged.requests > 0 {
            round_6(err_total as f64 / merged.requests as f64)
        } else {
            0.0
        };
        let rps = if meta.measured_s > 0.0 {
            round_3(merged.ok as f64 / meta.measured_s)
        } else {
            0.0
        };

        total_requests += merged.requests;
        total_ok += merged.ok;
        total_errors.add_assign(&merged.errors);
        total_measured_s += meta.measured_s;

        stage_summaries.push(StageSummary {
            stage: meta.stage,
            clients: meta.clients,
            duration_s: meta.duration_s,
            measured_s: meta.measured_s,
            requests: merged.requests,
            ok: merged.ok,
            errors: merged.errors,
            error_rate,
            rps,
            bytes_in: merged.bytes_in,
            latency_ms: LatencyMs::from_histogram(&merged.hist),
            think_time_ms_actual: merged.mean_think_time_ms(),
        });
    }

    let total_error_rate = if total_requests > 0 {
        round_6(total_errors.total() as f64 / total_requests as f64)
    } else {
        0.0
    };

    let summary = SummaryRecord {
        driver: "ramp-http".to_string(),
        driver_version: env!("CARGO_PKG_VERSION").to_string(),
        load_model: "closed-loop".to_string(),
        started_at,
        finished_at,
        load_started_ts,
        config,
        stages: stage_summaries,
        totals: TotalsSummary {
            requests: total_requests,
            ok: total_ok,
            errors: total_errors,
            error_rate: total_error_rate,
            measured_s: round_3(total_measured_s),
        },
        response_sample,
    };

    let mut summary_bytes = serde_json::to_vec_pretty(&summary)
        .map_err(|e| format!("failed to serialize summary.json: {e}"))?;
    summary_bytes.push(b'\n');
    fs::write(&summary_tmp, &summary_bytes)
        .map_err(|e| format!("failed to write '{}': {e}", summary_tmp.display()))?;
    fs::rename(&summary_tmp, &summary_final)
        .map_err(|e| format!("failed to finalize '{}': {e}", summary_final.display()))?;

    Ok(summary)
}

#[allow(clippy::too_many_arguments)]
fn run_worker(
    tid: usize,
    num_threads: usize,
    addr: SocketAddr,
    req_bytes_arc: Arc<[u8]>,
    is_head: bool,
    cfg: Arc<Config>,
    schedule: Arc<Schedule>,
    t0: Instant,
    tx: mpsc::Sender<WorkerMsg>,
) -> Result<(), String> {
    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_io()
        .enable_time()
        .build()
        .map_err(|e| format!("failed to build tokio current_thread runtime: {e}"))?;

    let local = LocalSet::new();
    rt.block_on(local.run_until(async move {
        let state = Rc::new(RefCell::new(WorkerState::new()));
        let active_clients: Rc<RefCell<BTreeMap<usize, ClientHandle>>> =
            Rc::new(RefCell::new(BTreeMap::new()));
        let mut draining_joins: Vec<JoinHandle<()>> = Vec::new();
        let mut ramp_handles: Vec<JoinHandle<()>> = Vec::new();

        let (global_stop_tx, global_stop_rx) = watch::channel(false);

        let client_cfg = Rc::new(ClientConfig {
            addr,
            req_bytes: Rc::<[u8]>::from(req_bytes_arc.as_ref()),
            is_head,
            think_time_ms: cfg.think_time_ms,
            think_time_jitter: cfg.think_time_jitter,
            request_timeout: Duration::from_millis(cfg.request_timeout_ms),
            connect_timeout: Duration::from_millis(cfg.connect_timeout_ms),
            seed: cfg.seed,
        });

        let total_buckets = schedule.buckets.len();
        for (idx, bucket) in schedule.buckets.iter().enumerate() {
            let bucket_start = t0 + Duration::from_secs_f64(bucket.t_s);
            let bucket_end = t0 + Duration::from_secs_f64(bucket.t_end_s);

            if idx == 0 {
                tokio::time::sleep_until(tokio::time::Instant::from_std(bucket_start)).await;
            }

            {
                let mut st = state.borrow_mut();
                st.in_hold = bucket.phase == Phase::Hold;
                if bucket.is_stage_hold_start {
                    st.stage.reset();
                }
            }

            if bucket.is_stage_start {
                // Cancel any unfinished ramp-up spawns from the previous stage.
                for h in ramp_handles.drain(..) {
                    h.abort();
                }

                let prev = bucket.prev_clients;
                let target = bucket.clients;

                // Ensure any client from the previous stage whose delayed ramp spawn was
                // still pending is started immediately (up to target).
                let carry_over = prev.min(target);
                for cid in 0..carry_over {
                    if cid % num_threads == tid && !active_clients.borrow().contains_key(&cid) {
                        spawn_client(
                            cid,
                            &client_cfg,
                            &state,
                            &active_clients,
                            &global_stop_rx,
                            &tx,
                        );
                    }
                }

                if target > prev {
                    let added = target - prev;
                    let ramp_s = bucket.ramp_duration_s;

                    if ramp_s <= 0.0 {
                        for cid in prev..target {
                            if cid % num_threads == tid {
                                spawn_client(
                                    cid,
                                    &client_cfg,
                                    &state,
                                    &active_clients,
                                    &global_stop_rx,
                                    &tx,
                                );
                            }
                        }
                    } else {
                        // Spawn this worker's added clients evenly over `ramp_s`.
                        let mut my_spawns: Vec<(usize, Instant)> = Vec::new();
                        for cid in prev..target {
                            if cid % num_threads == tid {
                                let k = cid - prev;
                                let offset_s = ramp_s * (k as f64) / (added as f64);
                                let at = bucket_start + Duration::from_secs_f64(offset_s);
                                my_spawns.push((cid, at));
                            }
                        }
                        if !my_spawns.is_empty() {
                            let ccfg = Rc::clone(&client_cfg);
                            let st_rc = Rc::clone(&state);
                            let ac_rc = Rc::clone(&active_clients);
                            let mut stop_rx = global_stop_rx.clone();
                            let tx_r = tx.clone();

                            let rh = tokio::task::spawn_local(async move {
                                for (cid, at) in my_spawns {
                                    let sleep_fut = tokio::time::sleep_until(
                                        tokio::time::Instant::from_std(at),
                                    );
                                    tokio::select! {
                                        biased;
                                        _ = stop_rx.wait_for(|&s| s) => return,
                                        _ = sleep_fut => {}
                                    }
                                    if st_rc.borrow().stop_issuing {
                                        return;
                                    }
                                    spawn_client(cid, &ccfg, &st_rc, &ac_rc, &stop_rx, &tx_r);
                                }
                            });
                            ramp_handles.push(rh);
                        }
                    }
                } else if target < prev {
                    // Ramp down: signal excess clients cleanly.
                    let mut map = active_clients.borrow_mut();
                    let to_remove: Vec<usize> =
                        map.keys().copied().filter(|&cid| cid >= target).collect();
                    for cid in to_remove {
                        if let Some(ch) = map.remove(&cid) {
                            let _ = ch.stop_tx.send(true);
                            draining_joins.push(ch.join);
                        }
                    }
                }
            }

            tokio::time::sleep_until(tokio::time::Instant::from_std(bucket_end)).await;

            let is_last_bucket = idx + 1 == total_buckets;
            if is_last_bucket {
                // Clean stop: stop issuing new requests, abort pending ramps, wake sleepers,
                // and drain already-in-flight HTTP requests before taking the final snapshot.
                state.borrow_mut().stop_issuing = true;
                let _ = global_stop_tx.send(true);
                for h in ramp_handles.drain(..) {
                    h.abort();
                }

                let joins: Vec<JoinHandle<()>> = {
                    let mut map = active_clients.borrow_mut();
                    let mut v = Vec::with_capacity(map.len());
                    let keys: Vec<usize> = map.keys().copied().collect();
                    for k in keys {
                        if let Some(ch) = map.remove(&k) {
                            let _ = ch.stop_tx.send(true);
                            v.push(ch.join);
                        }
                    }
                    v
                };

                for j in joins {
                    let _ = j.await;
                }
                for j in draining_joins.drain(..) {
                    let _ = j.await;
                }
            }

            let interval_acc = state.borrow_mut().interval.take();
            let _ = tx.send(WorkerMsg::Bucket {
                bucket_idx: bucket.index,
                acc: interval_acc,
            });

            if bucket.is_stage_hold_end {
                let stage_acc = {
                    let mut st = state.borrow_mut();
                    st.in_hold = false;
                    st.stage.take()
                };
                let _ = tx.send(WorkerMsg::Stage {
                    stage: bucket.stage,
                    acc: stage_acc,
                });
            }
        }
    }));

    Ok(())
}

fn spawn_client(
    cid: usize,
    cfg: &Rc<ClientConfig>,
    state: &Rc<RefCell<WorkerState>>,
    active_clients: &Rc<RefCell<BTreeMap<usize, ClientHandle>>>,
    global_stop_rx: &watch::Receiver<bool>,
    tx: &mpsc::Sender<WorkerMsg>,
) {
    let (client_stop_tx, client_stop_rx) = watch::channel(false);
    let cfg_c = Rc::clone(cfg);
    let state_c = Rc::clone(state);
    let gstop = global_stop_rx.clone();
    let tx_c = tx.clone();

    let join = tokio::task::spawn_local(async move {
        run_client(cid, cfg_c, state_c, gstop, client_stop_rx, tx_c).await;
    });

    active_clients.borrow_mut().insert(
        cid,
        ClientHandle {
            stop_tx: client_stop_tx,
            join,
        },
    );
}

async fn run_client(
    cid: usize,
    cfg: Rc<ClientConfig>,
    state: Rc<RefCell<WorkerState>>,
    mut global_stop: watch::Receiver<bool>,
    mut client_stop: watch::Receiver<bool>,
    tx: mpsc::Sender<WorkerMsg>,
) {
    let mut rng = SplitMix64::for_client(cfg.seed, cid);
    let mut conn: Option<(TcpStream, bool)> = None;
    let mut buf = vec![0u8; 8192];
    let mut backoff_ms = 0u64;
    // Closed-loop sleep-overshoot accumulator (microseconds). Tracks only
    // (actual_sleep - target_sleep) — never request latency — so tokio's 1 ms
    // timer-wheel rounding and OS wakeup slack cancel out in the mean.
    let mut think_debt_us = 0.0_f64;
    let base_think_us = (cfg.think_time_ms * 1000.0).max(0.0);

    loop {
        if *global_stop.borrow() || *client_stop.borrow() || state.borrow().stop_issuing {
            break;
        }

        // If reusing a keep-alive connection after idle think time, probe for peer FIN/RST
        // before starting the request timer so stale idle sockets reconnect cleanly.
        if let Some((ref stream, reused)) = conn {
            if reused && cfg.think_time_ms > 0.0 {
                let mut probe = [0u8; 1];
                match stream.try_read(&mut probe) {
                    Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {}
                    _ => {
                        conn = None;
                    }
                }
            }
        }

        if conn.is_none() {
            let connect_fut = tokio::time::timeout(cfg.connect_timeout, TcpStream::connect(cfg.addr));
            let res = tokio::select! {
                biased;
                _ = global_stop.wait_for(|&s| s) => break,
                _ = client_stop.wait_for(|&s| s) => break,
                r = connect_fut => r,
            };

            match res {
                Ok(Ok(stream)) => {
                    let _ = stream.set_nodelay(true);
                    conn = Some((stream, false));
                    backoff_ms = 0;
                }
                _ => {
                    {
                        let mut st = state.borrow_mut();
                        st.interval.record_connect_error();
                        if st.in_hold {
                            st.stage.record_connect_error();
                        }
                    }
                    backoff_ms = if backoff_ms == 0 {
                        25
                    } else {
                        (backoff_ms * 2).min(1000)
                    };
                    // Back-off with +/- 20% jitter so reconnecting clients don't synchronize.
                    let jitter_factor = 0.8 + rng.next_f64() * 0.4;
                    let sleep_ms = ((backoff_ms as f64) * jitter_factor).round().max(1.0) as u64;
                    tokio::select! {
                        biased;
                        _ = global_stop.wait_for(|&s| s) => break,
                        _ = client_stop.wait_for(|&s| s) => break,
                        _ = tokio::time::sleep(Duration::from_millis(sleep_ms)) => {}
                    }
                    continue;
                }
            }
        }

        // Final check right before putting bytes on the wire so we never initiate a request
        // after the schedule has ended.
        if *global_stop.borrow() || *client_stop.borrow() || state.borrow().stop_issuing {
            break;
        }

        let Some((stream, reused)) = conn.as_mut() else {
            continue;
        };

        let req_start = Instant::now();
        let outcome = tokio::time::timeout(
            cfg.request_timeout,
            send_and_read(stream, &cfg.req_bytes, &mut buf, cfg.is_head),
        )
        .await;
        let elapsed_us = req_start.elapsed().as_micros() as u64;

        match outcome {
            Ok(Ok(resp)) => {
                *reused = true;
                if resp.should_close {
                    conn = None;
                }
                let mut st = state.borrow_mut();
                if !st.sample_sent {
                    st.sample_sent = true;
                    let _ = tx.send(WorkerMsg::Sample(ResponseSample {
                        status: resp.status,
                        headers_bytes: resp.headers_bytes,
                        body_bytes: resp.body_bytes,
                    }));
                }
                let bytes_in = resp.bytes_in as u64;
                match resp.status {
                    200..=299 => {
                        st.interval.record_ok(elapsed_us, bytes_in);
                        if st.in_hold {
                            st.stage.record_ok(elapsed_us, bytes_in);
                        }
                    }
                    400..=499 => {
                        st.interval.record_http_4xx(bytes_in);
                        if st.in_hold {
                            st.stage.record_http_4xx(bytes_in);
                        }
                    }
                    500..=599 => {
                        st.interval.record_http_5xx(bytes_in);
                        if st.in_hold {
                            st.stage.record_http_5xx(bytes_in);
                        }
                    }
                    _ => {
                        st.interval.record_other_error(bytes_in);
                        if st.in_hold {
                            st.stage.record_other_error(bytes_in);
                        }
                    }
                }
            }
            Ok(Err(_)) => {
                conn = None;
                let mut st = state.borrow_mut();
                st.interval.record_other_error(0);
                if st.in_hold {
                    st.stage.record_other_error(0);
                }
            }
            Err(_elapsed) => {
                // Request timed out: drop socket so unread bytes never desynchronize framing,
                // count as timeout error, and NEVER add to the latency histogram.
                conn = None;
                let mut st = state.borrow_mut();
                st.interval.record_timeout();
                if st.in_hold {
                    st.stage.record_timeout();
                }
            }
        }

        if *global_stop.borrow() || *client_stop.borrow() || state.borrow().stop_issuing {
            break;
        }

        if cfg.think_time_ms > 0.0 {
            let target_us =
                rng.sample_think_time_us(cfg.think_time_ms, cfg.think_time_jitter) as f64;
            let adjusted_us = (target_us - think_debt_us).max(0.0).round() as u64;
            let sleep_start = Instant::now();
            if adjusted_us > 0 {
                tokio::select! {
                    biased;
                    _ = global_stop.wait_for(|&s| s) => break,
                    _ = client_stop.wait_for(|&s| s) => break,
                    _ = tokio::time::sleep(Duration::from_micros(adjusted_us)) => {}
                }
            }
            let actual_us = sleep_start.elapsed().as_micros() as u64;
            think_debt_us = (think_debt_us + (actual_us as f64 - target_us))
                .clamp(-base_think_us, base_think_us);
            let mut st = state.borrow_mut();
            if st.in_hold {
                st.stage.record_think_time(actual_us);
            }
        }
    }
}
