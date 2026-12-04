//! Deterministic, fast per-client PRNG (SplitMix64) for seeded think-time jitter.

#[derive(Debug, Clone)]
pub struct SplitMix64 {
    state: u64,
}

impl SplitMix64 {
    pub fn new(seed: u64) -> Self {
        Self { state: seed }
    }

    /// Derive a deterministic per-client RNG from the global seed and global client id.
    pub fn for_client(global_seed: u64, client_id: usize) -> Self {
        let mixed = global_seed ^ (client_id as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15);
        let mut rng = Self::new(mixed);
        // Advance once to diffuse low-entropy seeds.
        let _ = rng.next_u64();
        rng
    }

    #[inline]
    pub fn next_u64(&mut self) -> u64 {
        self.state = self.state.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.state;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    /// Uniform f64 in [0.0, 1.0).
    #[inline]
    pub fn next_f64(&mut self) -> f64 {
        const SCALE: f64 = 1.0 / ((1u64 << 53) as f64);
        ((self.next_u64() >> 11) as f64) * SCALE
    }

    /// Sample think time in microseconds uniformly in
    /// `[think_time_ms * (1 - jitter), think_time_ms * (1 + jitter)]`.
    #[inline]
    pub fn sample_think_time_us(&mut self, think_time_ms: f64, jitter: f64) -> u64 {
        if think_time_ms <= 0.0 {
            return 0;
        }
        let base_us = think_time_ms * 1000.0;
        if jitter <= 0.0 {
            return base_us.round() as u64;
        }
        let u = self.next_f64() * 2.0 - 1.0; // [-1.0, 1.0)
        let factor = (1.0 + u * jitter).max(0.0);
        (base_us * factor).round() as u64
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deterministic_for_same_seed_and_client() {
        let mut a = SplitMix64::for_client(42, 7);
        let mut b = SplitMix64::for_client(42, 7);
        for _ in 0..100 {
            assert_eq!(a.next_u64(), b.next_u64());
        }
    }

    #[test]
    fn different_clients_diverge() {
        let mut a = SplitMix64::for_client(42, 0);
        let mut b = SplitMix64::for_client(42, 1);
        assert_ne!(a.next_u64(), b.next_u64());
    }

    #[test]
    fn think_time_jitter_bounds_and_mean() {
        let mut rng = SplitMix64::for_client(12345, 3);
        let n = 10_000;
        let mut sum = 0.0;
        for _ in 0..n {
            let us = rng.sample_think_time_us(10.0, 0.1);
            assert!((9_000..=11_000).contains(&us), "out of bounds: {us}");
            sum += us as f64;
        }
        let mean = sum / (n as f64);
        assert!((mean - 10_000.0).abs() < 100.0, "unexpected mean: {mean}");
    }

    #[test]
    fn zero_think_time_and_zero_jitter() {
        let mut rng = SplitMix64::for_client(1, 0);
        assert_eq!(rng.sample_think_time_us(0.0, 0.5), 0);
        assert_eq!(rng.sample_think_time_us(12.5, 0.0), 12_500);
    }
}
