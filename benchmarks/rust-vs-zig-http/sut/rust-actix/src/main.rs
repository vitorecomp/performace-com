use std::env;
use std::io;

use actix_web::http::KeepAlive;
use actix_web::{App, HttpServer, web};
use serde::Serialize;

#[derive(Serialize)]
struct JsonPayload {
    message: &'static str,
    status: &'static str,
    code: u16,
}

async fn hello() -> &'static str {
    "Hello, world!"
}

async fn json() -> web::Json<JsonPayload> {
    web::Json(JsonPayload {
        message: "Hello, world!",
        status: "ok",
        code: 200,
    })
}

fn parse_workers() -> io::Result<usize> {
    match env::var("WORKERS") {
        Ok(raw) => {
            let trimmed = raw.trim();
            let count = trimmed.parse::<usize>().map_err(|err| {
                io::Error::new(
                    io::ErrorKind::InvalidInput,
                    format!("invalid WORKERS value '{trimmed}': {err}"),
                )
            })?;
            if count == 0 {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "WORKERS must be at least 1",
                ));
            }
            Ok(count)
        }
        Err(env::VarError::NotPresent) => Ok(4),
        Err(err) => Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("failed to read WORKERS: {err}"),
        )),
    }
}

#[actix_web::main]
async fn main() -> io::Result<()> {
    let workers = parse_workers()?;

    HttpServer::new(|| {
        App::new()
            .route("/hello", web::get().to(hello))
            .route("/json", web::get().to(json))
    })
    .workers(workers)
    .backlog(16384)
    .max_connections(16384)
    .keep_alive(KeepAlive::Os)
    .bind(("0.0.0.0", 8080))?
    .run()
    .await
}
