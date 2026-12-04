#!/usr/bin/env bash
# Compute Engine startup script for perfbench benchmark hosts.
# Sets HOME=/root, waits for outbound NAT, ensures a container runtime is ready,
# fetches and unpacks bundle.tar.gz from the GCS bus using the instance metadata
# token + curl (no gcloud/gsutil), and launches the perfbench host agent.

set -euo pipefail

usage() {
  cat <<'EOF'
Usage: bootstrap.sh [--help]

Compute Engine startup script for perfbench hosts (sut, loadgen, dependency).
Reads instance metadata attributes:
  perfbench-role    Host role: sut | loadgen | dependency
  perfbench-bus     GCS bus URL: gs://<bucket>/<prefix>
  perfbench-run-id  Run identifier
  perfbench-epoch   Provisioning epoch (default: 1)

Requires no gcloud or gsutil; talks to the GCS JSON API with curl and the
Compute Engine metadata server OAuth token.
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi

export HOME="/root"
export DEBIAN_FRONTEND="noninteractive"
export NEEDRESTART_SUSPEND="1"
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

LOG_FILE="/var/log/perfbench-bootstrap.log"
BUNDLE_DIR="/opt/perfbench/bundle"
WORK_DIR="/var/lib/perfbench"
APT_OPTS=(
  -o DPkg::Lock::Timeout=180
  -o Dpkg::Options::=--force-confdef
  -o Dpkg::Options::=--force-confold
)

ROLE=""
BUS_URL=""
RUN_ID=""
EPOCH="1"
BUS_BUCKET=""
BUS_PREFIX=""
TEE_PID=""

mds_get() {
  local path="$1"
  local attempt
  for attempt in 1 2 3 4 5; do
    if out="$(curl -fsSL --max-time 10 -H "Metadata-Flavor: Google" \
      "http://metadata.google.internal/computeMetadata/v1/${path}" 2>/dev/null)"; then
      printf '%s' "$out"
      return 0
    fi
    sleep 1
  done
  return 1
}

get_access_token() {
  local raw
  raw="$(mds_get "instance/service-accounts/default/token")" || return 1
  python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])' <<< "$raw"
}

url_encode() {
  python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"
}

parse_bus_url() {
  local url="${1%/}"
  if [[ "$url" != gs://* ]]; then
    echo "[fatal] perfbench-bus must start with gs://, got: ${url}" >&2
    return 1
  fi
  local rest="${url#gs://}"
  if [[ "$rest" == */* ]]; then
    BUS_BUCKET="${rest%%/*}"
    BUS_PREFIX="${rest#*/}"
  else
    BUS_BUCKET="$rest"
    BUS_PREFIX=""
  fi
  if [[ -z "$BUS_BUCKET" || ! "$BUS_BUCKET" =~ ^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$ ]]; then
    echo "[fatal] Invalid GCS bucket name in perfbench-bus: ${BUS_BUCKET}" >&2
    return 1
  fi
}

bus_object_path() {
  local key="${1#/}"
  if [[ -n "$BUS_PREFIX" ]]; then
    printf '%s/%s' "$BUS_PREFIX" "$key"
  else
    printf '%s' "$key"
  fi
}

upload_bootstrap_log() {
  [[ -z "$BUS_BUCKET" || -z "$ROLE" || ! -f "$LOG_FILE" ]] && return 0
  local token obj encoded
  token="$(get_access_token 2>/dev/null || true)"
  [[ -z "$token" ]] && return 0
  obj="$(bus_object_path "logs/${ROLE}-bootstrap-e${EPOCH}.log")"
  encoded="$(url_encode "$obj" 2>/dev/null || true)"
  [[ -z "$encoded" ]] && return 0
  curl -fsS --max-time 30 -X POST \
    -H "Authorization: Bearer ${token}" \
    -H "Content-Type: text/plain; charset=utf-8" \
    --data-binary "@${LOG_FILE}" \
    "https://storage.googleapis.com/upload/storage/v1/b/${BUS_BUCKET}/o?uploadType=media&name=${encoded}" \
    >/dev/null 2>&1 || true
}

on_exit() {
  local rc=$?
  local banner="=== [bootstrap] Exiting at $(date -u +%Y-%m-%dT%H:%M:%SZ) (rc=${rc}) ==="
  echo "$banner"
  if [[ -n "$TEE_PID" ]]; then
    exec >/dev/null 2>&1
    wait "$TEE_PID" 2>/dev/null || true
    TEE_PID=""
  else
    [[ -f "$LOG_FILE" ]] && printf '%s\n' "$banner" >> "$LOG_FILE"
  fi
  sync || true
  upload_bootstrap_log
  exit "$rc"
}

load_metadata() {
  ROLE="$(mds_get "instance/attributes/perfbench-role" || true)"
  BUS_URL="$(mds_get "instance/attributes/perfbench-bus" || true)"
  RUN_ID="$(mds_get "instance/attributes/perfbench-run-id" || true)"
  EPOCH="$(mds_get "instance/attributes/perfbench-epoch" || true)"
  EPOCH="${EPOCH:-1}"

  case "$ROLE" in
    sut|loadgen|dependency) ;;
    *)
      echo "[fatal] Invalid or missing perfbench-role metadata: '${ROLE}'" >&2
      exit 1
      ;;
  esac
  if [[ -z "$RUN_ID" || ! "$RUN_ID" =~ ^[a-z0-9-]+$ ]]; then
    echo "[fatal] Invalid or missing perfbench-run-id metadata: '${RUN_ID}'" >&2
    exit 1
  fi
  parse_bus_url "$BUS_URL"
  echo "[bootstrap] Metadata loaded: role=${ROLE} run_id=${RUN_ID} epoch=${EPOCH} bus=${BUS_URL}"
}

wait_for_nat() {
  echo "[bootstrap] Waiting for outbound connectivity (Cloud NAT)..."
  local attempt
  for attempt in $(seq 1 40); do
    if curl -fsSLI --max-time 5 https://archive.ubuntu.com >/dev/null 2>&1; then
      echo "[bootstrap] Outbound connectivity ready (attempt ${attempt})."
      return 0
    fi
    sleep 3
  done
  echo "[fatal] Outbound connectivity via Cloud NAT did not come up within 120s." >&2
  exit 1
}

apt_install_with_retry() {
  local attempt
  for attempt in 1 2 3; do
    if apt-get "${APT_OPTS[@]}" update -qq \
      && apt-get "${APT_OPTS[@]}" install -y -qq "$@"; then
      return 0
    fi
    echo "[bootstrap] apt-get attempt ${attempt} failed; retrying in 5s..." >&2
    sleep 5
  done
  return 1
}

ensure_container_runtime() {
  if command -v docker >/dev/null 2>&1; then
    systemctl start docker >/dev/null 2>&1 || true
    if docker info >/dev/null 2>&1; then
      echo "[bootstrap] Using pre-installed docker."
      return 0
    fi
  fi

  echo "[bootstrap] Installing docker.io container runtime..."
  if apt_install_with_retry ca-certificates curl tar gzip python3 docker.io; then
    apt-get "${APT_OPTS[@]}" install -y -qq docker-buildx >/dev/null 2>&1 || true
    systemctl enable --now docker
    local i
    for i in $(seq 1 20); do
      if docker info >/dev/null 2>&1; then
        echo "[bootstrap] docker is ready."
        return 0
      fi
      sleep 1
    done
  fi

  echo "[bootstrap] docker.io unavailable; falling back to podman..."
  apt_install_with_retry ca-certificates curl tar gzip python3 podman uidmap slirp4netns netavark
  mkdir -p /etc/containers/registries.conf.d
  cat > /etc/containers/registries.conf.d/99-perfbench.conf <<'CONF'
unqualified-search-registries = ["docker.io"]
short-name-mode = "permissive"
CONF
  if ! podman info >/dev/null 2>&1; then
    echo "[fatal] Neither docker nor podman is functional." >&2
    exit 1
  fi
  echo "[bootstrap] podman is ready."
}

fetch_and_unpack_bundle() {
  local tmp_tar="/tmp/perfbench-bundle-${RUN_ID}.tar.gz"
  local obj encoded url token http_code attempt
  obj="$(bus_object_path "bundle.tar.gz")"
  encoded="$(url_encode "$obj")"
  url="https://storage.googleapis.com/storage/v1/b/${BUS_BUCKET}/o/${encoded}?alt=media"

  echo "[bootstrap] Fetching bundle from ${BUS_URL%/}/bundle.tar.gz..."
  for attempt in $(seq 1 60); do
    token="$(get_access_token || true)"
    if [[ -n "$token" ]]; then
      rm -f "$tmp_tar"
      http_code="$(curl -sS --max-time 120 -w '%{http_code}' \
        -H "Authorization: Bearer ${token}" \
        -o "$tmp_tar" "$url" || printf '000')"
      if [[ "$http_code" == "200" && -s "$tmp_tar" ]]; then
        rm -rf "$BUNDLE_DIR"
        mkdir -p "$BUNDLE_DIR" "$WORK_DIR"
        if tar -xzf "$tmp_tar" -C "$BUNDLE_DIR"; then
          rm -f "$tmp_tar"
          echo "[bootstrap] Unpacked bundle to ${BUNDLE_DIR} (attempt ${attempt})."
          return 0
        fi
        echo "[bootstrap] Bundle archive unpack failed on attempt ${attempt}; retrying..." >&2
      else
        echo "[bootstrap] Bundle fetch HTTP ${http_code} (attempt ${attempt}/60); waiting..."
      fi
    else
      echo "[bootstrap] Metadata token unavailable (attempt ${attempt}/60); waiting..."
    fi
    sleep 5
  done

  echo "[fatal] Could not fetch bundle.tar.gz from ${BUS_URL} after 60 attempts." >&2
  exit 1
}

main() {
  mkdir -p "$(dirname "$LOG_FILE")"
  local log_pipe="/tmp/perfbench-bootstrap-pipe.$$"
  rm -f "$log_pipe"
  mkfifo "$log_pipe"
  tee -a "$LOG_FILE" < "$log_pipe" &
  TEE_PID=$!
  exec > "$log_pipe" 2>&1
  rm -f "$log_pipe"
  trap on_exit EXIT

  echo "=== [bootstrap] Starting at $(date -u +%Y-%m-%dT%H:%M:%SZ) on $(hostname) (HOME=${HOME}) ==="
  load_metadata
  wait_for_nat
  ensure_container_runtime
  fetch_and_unpack_bundle

  echo "[bootstrap] Launching python3 -m helpers.agent ${ROLE} --bus ${BUS_URL} --work-dir ${WORK_DIR}"
  cd "$BUNDLE_DIR"
  python3 -m helpers.agent "$ROLE" --bus "$BUS_URL" --work-dir "$WORK_DIR"
}

main "$@"
