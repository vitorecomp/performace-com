FROM docker.io/library/rust:1.100.1-slim-bookworm@sha256:7f55bdacb9854ccd96333fc949abd7a6d8b8eff9e0e50463b4980dd2b30eba57 AS builder

WORKDIR /app
ENV CARGO_BUILD_JOBS=16

COPY Cargo.toml Cargo.lock ./
COPY src ./src

RUN cargo build --release --locked

FROM gcr.io/distroless/cc-debian12:nonroot@sha256:777e96cf322c46bc32aca926c263624c4dc8d7cf37e2fa65ba2c7e697318ebbb

COPY --from=builder /app/target/release/rust-actix-sut /usr/local/bin/rust-actix-sut

ENV WORKERS=4
EXPOSE 8080

USER nonroot:nonroot
ENTRYPOINT ["/usr/local/bin/rust-actix-sut"]
