//! Optional lightweight Prometheus text exposition server (`--metrics-addr`),
//! updated off the hot path once per interval by the aggregator.

use crate::metrics::{ErrorCounts, IntervalRecord};
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, RwLock};
use std::thread::{self, JoinHandle};
use std::time::Duration;

pub struct PromServer {
    addr: SocketAddr,
    body: Arc<RwLock<String>>,
    stop: Arc<AtomicBool>,
    handle: Option<JoinHandle<()>>,
}

impl PromServer {
    pub fn start(bind_addr: &str) -> Result<Self, String> {
        let listener = TcpListener::bind(bind_addr)
            .map_err(|e| format!("failed to bind --metrics-addr '{bind_addr}': {e}"))?;
        let addr = listener
            .local_addr()
            .map_err(|e| format!("failed to query metrics local_addr: {e}"))?;
        listener
            .set_nonblocking(true)
            .map_err(|e| format!("failed to set metrics listener nonblocking: {e}"))?;

        let body = Arc::new(RwLock::new(
            "# HELP ramp_http_up Whether ramp-http is running.\n# TYPE ramp_http_up gauge\nramp_http_up 1\n"
                .to_string(),
        ));
        let stop = Arc::new(AtomicBool::new(false));

        let body_clone = Arc::clone(&body);
        let stop_clone = Arc::clone(&stop);

        let handle = thread::Builder::new()
            .name("ramp-metrics".to_string())
            .spawn(move || {
                while !stop_clone.load(Ordering::Relaxed) {
                    match listener.accept() {
                        Ok((mut stream, _)) => {
                            let _ = stream.set_read_timeout(Some(Duration::from_millis(200)));
                            let _ = stream.set_write_timeout(Some(Duration::from_millis(200)));
                            let mut req = [0u8; 512];
                            let _ = stream.read(&mut req);
                            let payload = body_clone
                                .read()
                                .map(|s| s.clone())
                                .unwrap_or_default();
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: text/plain; version=0.0.4; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                payload.len(),
                                payload
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                            thread::sleep(Duration::from_millis(25));
                        }
                        Err(_) => {
                            thread::sleep(Duration::from_millis(50));
                        }
                    }
                }
            })
            .map_err(|e| format!("failed to spawn metrics server thread: {e}"))?;

        Ok(Self {
            addr,
            body,
            stop,
            handle: Some(handle),
        })
    }

    pub fn local_addr(&self) -> SocketAddr {
        self.addr
    }

    pub fn update(
        &self,
        interval: &IntervalRecord,
        cum_requests: u64,
        cum_ok: u64,
        cum_errors: &ErrorCounts,
        cum_bytes_in: u64,
    ) {
        let mut text = String::with_capacity(1024);
        text.push_str("# HELP ramp_http_up Whether ramp-http is running.\n");
        text.push_str("# TYPE ramp_http_up gauge\nramp_http_up 1\n");
        text.push_str("# TYPE ramp_http_stage gauge\n");
        text.push_str(&format!("ramp_http_stage {}\n", interval.stage));
        text.push_str("# TYPE ramp_http_clients gauge\n");
        text.push_str(&format!("ramp_http_clients {}\n", interval.clients));
        text.push_str("# TYPE ramp_http_interval_rps gauge\n");
        text.push_str(&format!("ramp_http_interval_rps {}\n", interval.rps));
        text.push_str("# TYPE ramp_http_requests_total counter\n");
        text.push_str(&format!("ramp_http_requests_total {cum_requests}\n"));
        text.push_str("# TYPE ramp_http_ok_total counter\n");
        text.push_str(&format!("ramp_http_ok_total {cum_ok}\n"));
        text.push_str("# TYPE ramp_http_bytes_in_total counter\n");
        text.push_str(&format!("ramp_http_bytes_in_total {cum_bytes_in}\n"));
        text.push_str("# TYPE ramp_http_errors_total counter\n");
        text.push_str(&format!(
            "ramp_http_errors_total{{kind=\"timeout\"}} {}\n",
            cum_errors.timeout
        ));
        text.push_str(&format!(
            "ramp_http_errors_total{{kind=\"connect\"}} {}\n",
            cum_errors.connect
        ));
        text.push_str(&format!(
            "ramp_http_errors_total{{kind=\"http_4xx\"}} {}\n",
            cum_errors.http_4xx
        ));
        text.push_str(&format!(
            "ramp_http_errors_total{{kind=\"http_5xx\"}} {}\n",
            cum_errors.http_5xx
        ));
        text.push_str(&format!(
            "ramp_http_errors_total{{kind=\"other\"}} {}\n",
            cum_errors.other
        ));
        if let (Some(p50), Some(p90), Some(p95), Some(p99), Some(p999)) = (
            interval.latency_ms.p50,
            interval.latency_ms.p90,
            interval.latency_ms.p95,
            interval.latency_ms.p99,
            interval.latency_ms.p999,
        ) {
            text.push_str("# TYPE ramp_http_interval_latency_ms gauge\n");
            text.push_str(&format!("ramp_http_interval_latency_ms{{quantile=\"0.5\"}} {p50}\n"));
            text.push_str(&format!("ramp_http_interval_latency_ms{{quantile=\"0.9\"}} {p90}\n"));
            text.push_str(&format!("ramp_http_interval_latency_ms{{quantile=\"0.95\"}} {p95}\n"));
            text.push_str(&format!("ramp_http_interval_latency_ms{{quantile=\"0.99\"}} {p99}\n"));
            text.push_str(&format!("ramp_http_interval_latency_ms{{quantile=\"0.999\"}} {p999}\n"));
        }
        if let Ok(mut guard) = self.body.write() {
            *guard = text;
        }
    }

    pub fn stop(mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

impl Drop for PromServer {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::metrics::LatencyMs;
    use crate::schedule::Phase;
    use std::net::TcpStream;

    #[test]
    fn serves_prometheus_text_format() {
        let srv = PromServer::start("127.0.0.1:0").unwrap();
        let addr = srv.local_addr();
        let rec = IntervalRecord {
            t_s: 0.0,
            t_end_s: 1.0,
            ts: 1_764_818_100.0,
            stage: 1,
            phase: Phase::Hold,
            clients: 10,
            requests: 100,
            ok: 99,
            errors: ErrorCounts {
                timeout: 1,
                ..ErrorCounts::default()
            },
            rps: 99.0,
            bytes_in: 12345,
            latency_ms: LatencyMs {
                p50: Some(1.0),
                p90: Some(2.0),
                p95: Some(3.0),
                p99: Some(4.0),
                p999: Some(5.0),
                max: Some(6.0),
                mean: Some(1.5),
            },
        };
        srv.update(&rec, 100, 99, &rec.errors, 12345);

        let mut stream = TcpStream::connect(addr).unwrap();
        stream.write_all(b"GET /metrics HTTP/1.1\r\nHost: localhost\r\n\r\n").unwrap();
        let mut resp = String::new();
        stream.read_to_string(&mut resp).unwrap();

        assert!(resp.starts_with("HTTP/1.1 200 OK\r\n"), "{resp}");
        assert!(resp.contains("ramp_http_requests_total 100\n"), "{resp}");
        assert!(resp.contains("ramp_http_ok_total 99\n"), "{resp}");
        assert!(resp.contains("ramp_http_errors_total{kind=\"timeout\"} 1\n"), "{resp}");
        assert!(resp.contains("ramp_http_interval_latency_ms{quantile=\"0.99\"} 4\n"), "{resp}");
        srv.stop();
    }
}
