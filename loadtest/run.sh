#!/usr/bin/env bash
# `make loadtest`: k6 against the Compose stack's mock provider, then a report.
#
#   VUS=10 DURATION_S=30 make loadtest       # defaults
#   make loadtest PUBLISH=1                  # also write the results into docs/benchmarks.md
#
# The report refuses runs with any errors or missing metadata (see loadtest/report.py). Published
# numbers come from the public repo (design §7). Needs `make tools` and `docker compose up -d --wait`.
set -euo pipefail

GATEWAY=${GATEWAY_URL:-http://localhost:8080}
VUS=${VUS:-10}
DURATION_S=${DURATION_S:-30}
K6=.tools/bin/k6
[ -x "$K6" ] || { echo "k6 not found: run make tools first" >&2; exit 2; }
doorway() { docker compose exec -T gateway doorway "$@"; }

doorway tenants create loadtest --name "Load test" >/dev/null 2>&1 || true
doorway teams create loadtest bench >/dev/null 2>&1 || true
KEY=$(doorway keys create loadtest bench --name loadtest 2>/dev/null) || {
  echo "Could not create an API key. Is the stack up? Try: docker compose up -d --wait" >&2
  exit 1
}
mkdir -p results
echo "== k6: $VUS virtual users, ${DURATION_S}s per scenario (json, stream, mcp)"
"$K6" run --quiet --summary-export results/k6-summary.json \
  -e GATEWAY="$GATEWAY" -e KEY="$KEY" -e VUS="$VUS" -e DURATION_S="$DURATION_S" \
  loadtest/gateway.js
python3 loadtest/report.py meta --vus "$VUS" --duration-s "$DURATION_S" --k6 "$K6" \
  > results/meta.json
args=(results/k6-summary.json results/meta.json)
[ "${PUBLISH:-}" = "1" ] && args+=(--write docs/benchmarks.md)
python3 loadtest/report.py report "${args[@]}"
