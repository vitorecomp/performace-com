//! `ramp-http`: closed-loop stepped-ramp HTTP/1.1 load driver for perfbench.
//!
//! Each client is one persistent HTTP/1.1 keep-alive loop: write request, read
//! full response, sleep `think_time_ms` (with seeded jitter), repeat. Offered
//! load is `clients / think_time` while the server keeps up and naturally backs
//! off when latency rises (closed-loop model; NOT open-loop / constant arrival
//! rate).

pub mod config;
pub mod engine;
pub mod http1;
pub mod metrics;
pub mod prng;
pub mod prom;
pub mod schedule;
