use ramp_http::config::Config;
use ramp_http::engine;
use std::path::PathBuf;
use std::process::ExitCode;

const USAGE: &str = "\
ramp-http: closed-loop stepped-ramp HTTP/1.1 load driver for perfbench

Model:
  Each client holds one keep-alive HTTP/1.1 connection and loops: send request,
  read full response, sleep think_time_ms (with seeded jitter), repeat. This is
  a closed-loop load model (offered load is clients / think_time while the SUT
  keeps up, and slows down with SUT latency — NOT open-loop arrival rate).

Usage:
  ramp-http --config <path> [--metrics-addr <host:port>]
  ramp-http --help | --version

Options:
  --config <path>            Path to JSON driver configuration file (required)
  --metrics-addr <host:port> Optional HTTP bind address for Prometheus /metrics
  -h, --help                 Show this help message
  -V, --version              Show version
";

struct CliArgs {
    config: PathBuf,
    metrics_addr: Option<String>,
}

enum ParseOutcome {
    Run(CliArgs),
    Help,
    Version,
}

fn parse_args<I: IntoIterator<Item = String>>(iter: I) -> Result<ParseOutcome, String> {
    let mut args = iter.into_iter();
    let _bin = args.next();
    let mut config: Option<PathBuf> = None;
    let mut metrics_addr: Option<String> = None;

    while let Some(arg) = args.next() {
        match arg.as_str() {
            "-h" | "--help" => return Ok(ParseOutcome::Help),
            "-V" | "--version" => return Ok(ParseOutcome::Version),
            "--config" => {
                let val = args
                    .next()
                    .ok_or_else(|| "--config requires a file path".to_string())?;
                config = Some(PathBuf::from(val));
            }
            "--metrics-addr" => {
                let val = args
                    .next()
                    .ok_or_else(|| "--metrics-addr requires a <host:port> address".to_string())?;
                metrics_addr = Some(val);
            }
            other if other.starts_with("--config=") => {
                config = Some(PathBuf::from(&other["--config=".len()..]));
            }
            other if other.starts_with("--metrics-addr=") => {
                metrics_addr = Some(other["--metrics-addr=".len()..].to_string());
            }
            unknown => {
                return Err(format!("unknown argument '{unknown}' (try --help)"));
            }
        }
    }

    let config = config.ok_or_else(|| "missing required --config <path>".to_string())?;
    Ok(ParseOutcome::Run(CliArgs {
        config,
        metrics_addr,
    }))
}

fn main() -> ExitCode {
    let parsed = match parse_args(std::env::args()) {
        Ok(ParseOutcome::Help) => {
            print!("{USAGE}");
            return ExitCode::SUCCESS;
        }
        Ok(ParseOutcome::Version) => {
            println!("ramp-http {}", env!("CARGO_PKG_VERSION"));
            return ExitCode::SUCCESS;
        }
        Ok(ParseOutcome::Run(cli)) => cli,
        Err(msg) => {
            eprintln!("error: {msg}");
            return ExitCode::from(2);
        }
    };

    let cfg = match Config::from_file(&parsed.config) {
        Ok(c) => c,
        Err(msg) => {
            eprintln!("error: {msg}");
            return ExitCode::from(2);
        }
    };

    match engine::run(cfg, parsed.metrics_addr.as_deref()) {
        Ok(_) => ExitCode::SUCCESS,
        Err(msg) => {
            eprintln!("error: {msg}");
            ExitCode::from(1)
        }
    }
}
