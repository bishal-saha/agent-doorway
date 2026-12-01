#!/usr/bin/env bash
# Scenario 4: a provider outage. The alias "steady" (Compose's default DOORWAY_MODEL_ROUTES) tries
# mock-error-503 (the mock's fault injection: every call fails with a 503) and falls back to mock.
#
#   every call is answered by the fallback (X-Doorway-Model: mock), after retries on the failing
#   target; once the failing target has failed DOORWAY_BREAKER_FAILURE_THRESHOLD times (5 by
#   default) within the window, its breaker opens and calls go straight to the fallback (1 attempt).
#
# Needs the Compose stack (docker compose up -d --wait); mock provider, no API key.
set -euo pipefail

GATEWAY=${GATEWAY_URL:-http://localhost:8080}
doorway() { docker compose exec -T gateway doorway "$@"; }

# Its own tenant, under the default policy (every model allowed): the Kestrel teams' model lists
# don't include the "steady" alias.
doorway tenants create outage-demo --name "Outage demo" >/dev/null 2>&1 || true
doorway teams create outage-demo support >/dev/null 2>&1 || true
KEY=$(doorway keys create outage-demo support --name scenario-4 2>/dev/null) || {
  echo "Could not create an API key. Is the stack up? Try: docker compose up -d --wait" >&2
  exit 1
}
BODY='{"model": "steady", "messages": [{"role": "user", "content": "where is my order"}]}'

echo "== calls to the alias steady = [mock-error-503, mock]"
for call in 1 2 3 4 5 6 7 8; do
  headers=$(mktemp)
  status=$(curl -s -D "$headers" -o /dev/null -w '%{http_code}' "$GATEWAY/v1/chat/completions" \
    -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d "$BODY")
  model=$(grep -i '^x-doorway-model:' "$headers" | tr -d '\r' | cut -d' ' -f2)
  attempts=$(grep -i '^x-doorway-attempts:' "$headers" | tr -d '\r' | cut -d' ' -f2)
  echo "  call $call: HTTP $status  answered by $model after $attempts attempt(s)"
  rm -f "$headers"
done
echo "Grafana: Ops -> Breaker state by target (http://localhost:3000/d/doorway-ops?viewPanel=6) and Fallbacks (http://localhost:3000/d/doorway-ops?viewPanel=7)"
