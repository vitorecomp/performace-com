FROM docker.io/library/debian:bookworm-20261123-slim@sha256:311f7a192fd9a92b165a86b32fa3aae9005b11849bfb1db2d4fd784559ee464f AS builder

ARG ZIG_VERSION=0.17.1
ARG ZIG_SHA256=3581863e3cbcfd0fce0efc682ce7e9e93da96668a977791d356a26d2a7e9b17a

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL "https://ziglang.org/download/${ZIG_VERSION}/zig-x86_64-linux-${ZIG_VERSION}.tar.xz" -o /tmp/zig.tar.xz \
    && echo "${ZIG_SHA256}  /tmp/zig.tar.xz" | sha256sum -c - \
    && mkdir -p /usr/local/zig \
    && tar -xJf /tmp/zig.tar.xz --strip-components=1 -C /usr/local/zig \
    && rm -f /tmp/zig.tar.xz

ENV PATH="/usr/local/zig:${PATH}"
ENV ZIG_GLOBAL_CACHE_DIR="/tmp/zig-cache"

# Pre-seed Zig's package cache via curl (glibc DNS) so builds work reliably under
# rootless Podman/pasta and Docker alike; Zig verifies every hash against build.zig.zon.
RUN set -eu; \
    mkdir -p /tmp/zig-deps; \
    for spec in \
      "zzz https://github.com/tardy-org/zzz/archive/56bae659fd69f1cbd4201fb552f5adae4c51fd9c.tar.gz" \
      "secsock https://github.com/tardy-org/secsock/archive/3261e70d67e8a8abc387601c96c406bdf4d9d7ba.tar.gz" \
      "tardy https://github.com/tardy-org/tardy/archive/e420b8cc42b39ad1c1530cba36c719feb7c40d79.tar.gz" \
      "bearssl https://github.com/tardy-org/bearssl-zig/archive/4b3e60ebe99fbf2bd1a38ebbd9e0d7369b7966ea.tar.gz"; do \
      name="${spec%% *}"; \
      url="${spec#* }"; \
      curl -fsSL "$url" -o "/tmp/zig-deps/${name}.tar.gz"; \
      mkdir -p "/tmp/zig-deps/${name}"; \
      tar -xzf "/tmp/zig-deps/${name}.tar.gz" --strip-components=1 -C "/tmp/zig-deps/${name}"; \
      zig fetch "/tmp/zig-deps/${name}"; \
    done; \
    rm -rf /tmp/zig-deps

WORKDIR /app

COPY build.zig build.zig.zon ./
COPY src ./src

RUN zig build -Doptimize=ReleaseFast -j16 && chmod 0755 /app/zig-out/bin/zig-zzz-sut

FROM gcr.io/distroless/cc-debian12:nonroot@sha256:777e96cf322c46bc32aca926c263624c4dc8d7cf37e2fa65ba2c7e697318ebbb

COPY --from=builder /app/zig-out/bin/zig-zzz-sut /usr/local/bin/zig-zzz-sut

ENV WORKERS=4
EXPOSE 8080

USER nonroot:nonroot
ENTRYPOINT ["/usr/local/bin/zig-zzz-sut"]
