#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ $# -eq 0 || "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  cat <<'EOF'
Usage: ./run_benchmark.sh <slug> [options]

Run the full benchmark lifecycle (validate, provision, execute, destroy, collect,
report, and auto-commit for registered GCP runs). Equivalent to: ./bench run <slug> [...]

Common options:
  --local                Run locally using containers (defaults to smoke profile)
  --profile full|smoke   Load profile (default: smoke for --local, full for GCP)
  --trials N             Number of trials (default: 1)
  --spot | --on-demand   GCP VM provisioning model (default: spot)
  --project ID           GCP project ID
  --region R             GCP region (default: us-central1)
  --zones a,b            Comma-separated GCP zones
  --budget-usd X         Spend cap in USD (default: 5)
  --scenario S           Run only scenario S (repeatable)
  --candidate C          Run only candidate C (repeatable)
  --infra / --run / --destroy / --report   Run selected lifecycle phases only
  --keep-infra           Skip automatic destroy (prints loud warning)
  --allow-dirty          Allow running with uncommitted changes (never registers)
  --no-commit            Leave registered results uncommitted
  --push                 Push commit to remote branch
  --yes                  Skip confirmation prompt (still prints summary)
  -v, --verbose          Show full Terraform output and tracebacks
EOF
  exit 0
fi

exec "${ROOT_DIR}/bench" run "$@"
