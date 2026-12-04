//! Driver configuration schema and strict validation (contract 8.3).

use base64::Engine;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

fn default_scheme() -> String {
    "http".to_string()
}

fn default_interval_s() -> f64 {
    2.0
}

fn default_request_timeout_ms() -> u64 {
    1000
}

fn default_connect_timeout_ms() -> u64 {
    2000
}

fn default_seed() -> u64 {
    1
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct TargetConfig {
    #[serde(default = "default_scheme")]
    pub scheme: String,
    pub host: String,
    pub port: u16,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct RequestConfig {
    pub method: String,
    pub path: String,
    #[serde(default)]
    pub headers: BTreeMap<String, String>,
    #[serde(default)]
    pub body_b64: Option<String>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct WarmupConfig {
    pub clients: usize,
    pub duration_s: f64,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct StageConfig {
    pub clients: usize,
    pub duration_s: f64,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct Config {
    pub target: TargetConfig,
    pub out_dir: PathBuf,
    pub request: RequestConfig,
    #[serde(default)]
    pub warmup: Option<WarmupConfig>,
    pub stages: Vec<StageConfig>,
    #[serde(default = "default_interval_s")]
    pub interval_s: f64,
    #[serde(default)]
    pub settle_s: f64,
    #[serde(default)]
    pub think_time_ms: f64,
    #[serde(default)]
    pub think_time_jitter: f64,
    #[serde(default = "default_request_timeout_ms")]
    pub request_timeout_ms: u64,
    #[serde(default = "default_connect_timeout_ms")]
    pub connect_timeout_ms: u64,
    #[serde(default)]
    pub threads: usize,
    #[serde(default = "default_seed")]
    pub seed: u64,
    #[serde(default)]
    pub scenario: Option<String>,
}

impl Config {
    pub fn from_file(path: &Path) -> Result<Self, String> {
        let raw = std::fs::read_to_string(path)
            .map_err(|e| format!("failed to read config '{}': {e}", path.display()))?;
        Self::parse_json(&raw)
    }

    pub fn parse_json(raw: &str) -> Result<Self, String> {
        let cfg: Self =
            serde_json::from_str(raw).map_err(|e| format!("invalid config JSON: {e}"))?;
        cfg.validate()?;
        Ok(cfg)
    }

    pub fn validate(&self) -> Result<(), String> {
        if self.target.scheme != "http" {
            return Err(format!(
                "unsupported target.scheme '{}': ramp-http only supports 'http'",
                self.target.scheme
            ));
        }
        if self.target.host.trim().is_empty() {
            return Err("target.host must not be empty".to_string());
        }
        if self.target.port == 0 {
            return Err("target.port must be in 1..=65535".to_string());
        }
        if self.out_dir.as_os_str().is_empty() {
            return Err("out_dir must not be empty".to_string());
        }

        validate_http_token(&self.request.method, "request.method")?;
        if !self.request.path.starts_with('/')
            || self
                .request
                .path
                .bytes()
                .any(|b| b == b'\r' || b == b'\n' || b == b' ')
        {
            return Err(format!(
                "request.path '{}' must start with '/' and contain no whitespace or CR/LF",
                self.request.path
            ));
        }
        for (k, v) in &self.request.headers {
            validate_http_token(k, "request.headers key")?;
            if v.bytes().any(|b| b == b'\r' || b == b'\n') {
                return Err(format!(
                    "request.headers['{k}'] must not contain CR or LF characters"
                ));
            }
        }
        let _ = self.decoded_body()?;

        if !self.interval_s.is_finite() || self.interval_s <= 0.0 {
            return Err(format!(
                "interval_s must be finite and > 0 (got {})",
                self.interval_s
            ));
        }
        if !self.settle_s.is_finite() || self.settle_s < 0.0 {
            return Err(format!(
                "settle_s must be finite and >= 0 (got {})",
                self.settle_s
            ));
        }
        if !self.think_time_ms.is_finite() || self.think_time_ms < 0.0 {
            return Err(format!(
                "think_time_ms must be finite and >= 0 (got {})",
                self.think_time_ms
            ));
        }
        if !self.think_time_jitter.is_finite()
            || self.think_time_jitter < 0.0
            || self.think_time_jitter > 1.0
        {
            return Err(format!(
                "think_time_jitter must be in [0.0, 1.0] (got {})",
                self.think_time_jitter
            ));
        }
        if self.request_timeout_ms == 0 {
            return Err("request_timeout_ms must be > 0".to_string());
        }
        if self.connect_timeout_ms == 0 {
            return Err("connect_timeout_ms must be > 0".to_string());
        }

        if let Some(w) = &self.warmup {
            if !w.duration_s.is_finite() || w.duration_s < 0.0 {
                return Err(format!(
                    "warmup.duration_s must be finite and >= 0 (got {})",
                    w.duration_s
                ));
            }
            if w.duration_s > 0.0 && w.clients == 0 {
                return Err("warmup.clients must be > 0 when warmup.duration_s > 0".to_string());
            }
        }

        if self.stages.is_empty() {
            return Err("stages must contain at least one stage".to_string());
        }
        for (i, st) in self.stages.iter().enumerate() {
            let num = i + 1;
            if st.clients == 0 {
                return Err(format!("stage {num}: clients must be > 0"));
            }
            if !st.duration_s.is_finite() || st.duration_s <= 0.0 {
                return Err(format!(
                    "stage {num}: duration_s must be finite and > 0 (got {})",
                    st.duration_s
                ));
            }
            if st.duration_s <= self.settle_s {
                return Err(format!(
                    "stage {num}: duration_s ({}) must be strictly greater than settle_s ({})",
                    st.duration_s, self.settle_s
                ));
            }
        }

        Ok(())
    }

    pub fn decoded_body(&self) -> Result<Vec<u8>, String> {
        match &self.request.body_b64 {
            None => Ok(Vec::new()),
            Some(b64) => base64::engine::general_purpose::STANDARD
                .decode(b64)
                .map_err(|e| format!("invalid base64 in request.body_b64: {e}")),
        }
    }

    pub fn effective_threads(&self) -> usize {
        if self.threads == 0 {
            std::thread::available_parallelism()
                .map(|n| n.get())
                .unwrap_or(1)
        } else {
            self.threads
        }
    }
}

fn validate_http_token(s: &str, field: &str) -> Result<(), String> {
    if s.is_empty() {
        return Err(format!("{field} must not be empty"));
    }
    if s.bytes().any(|b| {
        !(b.is_ascii_alphanumeric()
            || matches!(
                b,
                b'!' | b'#'
                    | b'$'
                    | b'%'
                    | b'&'
                    | b'\''
                    | b'*'
                    | b'+'
                    | b'-'
                    | b'.'
                    | b'^'
                    | b'_'
                    | b'`'
                    | b'|'
                    | b'~'
            ))
    }) {
        return Err(format!("{field} '{s}' is not a valid HTTP token"));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn valid_json() -> &'static str {
        r#"{
            "target": {"scheme": "http", "host": "127.0.0.1", "port": 8080},
            "out_dir": "/tmp/out",
            "request": {"method": "GET", "path": "/hello", "headers": {}, "body_b64": null},
            "warmup": {"clients": 4, "duration_s": 2},
            "stages": [{"clients": 8, "duration_s": 4}],
            "interval_s": 1,
            "settle_s": 1,
            "think_time_ms": 10,
            "think_time_jitter": 0.1,
            "request_timeout_ms": 1000,
            "connect_timeout_ms": 2000,
            "threads": 2,
            "seed": 42
        }"#
    }

    #[test]
    fn parses_valid_config() {
        let cfg = Config::parse_json(valid_json()).expect("valid config");
        assert_eq!(cfg.target.port, 8080);
        assert_eq!(cfg.stages.len(), 1);
        assert_eq!(cfg.effective_threads(), 2);
    }

    #[test]
    fn rejects_settle_ge_duration() {
        let bad = valid_json().replace(r#""settle_s": 1"#, r#""settle_s": 4"#);
        let err = Config::parse_json(&bad).unwrap_err();
        assert!(err.contains("strictly greater than settle_s"), "{err}");
    }

    #[test]
    fn rejects_empty_stages() {
        let bad = valid_json().replace(
            r#""stages": [{"clients": 8, "duration_s": 4}]"#,
            r#""stages": []"#,
        );
        let err = Config::parse_json(&bad).unwrap_err();
        assert!(err.contains("at least one stage"), "{err}");
    }

    #[test]
    fn rejects_https_scheme() {
        let bad = valid_json().replace(r#""scheme": "http""#, r#""scheme": "https""#);
        let err = Config::parse_json(&bad).unwrap_err();
        assert!(err.contains("only supports 'http'"), "{err}");
    }

    #[test]
    fn rejects_bad_base64() {
        let bad = valid_json().replace(r#""body_b64": null"#, r#""body_b64": "!!!not-base64""#);
        let err = Config::parse_json(&bad).unwrap_err();
        assert!(err.contains("invalid base64"), "{err}");
    }

    #[test]
    fn rejects_zero_interval_and_bad_jitter() {
        let bad = valid_json().replace(r#""interval_s": 1"#, r#""interval_s": 0"#);
        assert!(Config::parse_json(&bad).is_err());

        let bad2 = valid_json().replace(r#""think_time_jitter": 0.1"#, r#""think_time_jitter": 1.5"#);
        assert!(Config::parse_json(&bad2).is_err());
    }

    #[test]
    fn rejects_crlf_in_path_or_header() {
        let bad = valid_json().replace(r#""/hello""#, r#""/hello\r\nEvil: 1""#);
        assert!(Config::parse_json(&bad).is_err());
    }
}
