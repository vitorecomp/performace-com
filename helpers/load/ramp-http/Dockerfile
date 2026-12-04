# Pinned Rust toolchain (Debian Trixie) matching Cargo.lock and glibc of final image.
FROM docker.io/library/rust:1.96.1-slim-trixie@sha256:31ee7fc65186be7e0e0ccb3f2ca305f14e4739e7642a1ae65753aa5d7b874523 AS builder

WORKDIR /src

# Build dependencies first for layer caching.
COPY Cargo.toml Cargo.lock ./
RUN mkdir -p src && printf 'fn main() {}\n' > src/main.rs && printf '' > src/lib.rs
RUN CARGO_BUILD_JOBS=16 cargo build --release --locked && rm -rf src

# Build the real binary.
COPY src ./src
RUN touch src/lib.rs src/main.rs && CARGO_BUILD_JOBS=16 cargo build --release --locked

# Small final image (matching Debian Trixie glibc).
FROM docker.io/library/debian:trixie-20261123-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

COPY --from=builder /src/target/release/ramp-http /usr/local/bin/ramp-http

ENTRYPOINT ["/usr/local/bin/ramp-http"]
