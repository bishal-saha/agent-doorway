#!/usr/bin/env bash
# The admin API and console: an admin key (made by the CLI, the only place that can), then the
# same service layer over HTTP. Everything here is read-only except creating the admin key.
#
#   1. whoami, tenants, the kestrel tenant's keys (prefixes only), budgets, recent blocks;
#   2. a policy validated with a deliberate typo (the error names the place, not the value);
#   3. an audit verify over the API: the same check as `doorway audit verify`;
#   4. a tenant key on the admin API: refused like no key at all;
#   5. the console's address. The admin key is printed once: it is the console's login.
#
# Needs the Compose stack (docker compose up -d --wait); mock provider, no API key.
set -euo pipefail

GATEWAY=${GATEWAY_URL:-http://localhost:8080}
API="$GATEWAY/admin/api/v1"
doorway() { docker compose exec -T gateway doorway "$@"; }
show() { python3 -c 'import json, sys; print("  " + json.dumps(json.load(sys.stdin))[:300])'; }

doorway tenants create kestrel --name "Kestrel Outfitters" >/dev/null 2>&1 || true
doorway teams create kestrel support >/dev/null 2>&1 || true
TENANT_KEY=$(doorway keys create kestrel support --name admin-tour 2>/dev/null)
ADMIN_KEY=$(doorway admin-keys create admin-tour 2>/dev/null) || {
  echo "Could not create an admin key. Is the stack up? Try: docker compose up -d --wait" >&2
  exit 1
}
api() { curl -s -H "Authorization: Bearer $ADMIN_KEY" "$@"; }

echo "== 1. the admin API, read-only"
echo "-- whoami"; api "$API/whoami" | show
echo "-- tenants"; api "$API/tenants" | show
echo "-- kestrel's API keys (prefixes only; a raw key is shown once, when it is created)"
api "$API/tenants/kestrel/keys" | show
echo "-- kestrel's budgets this month"; api "$API/tenants/kestrel/budgets" | show
echo "-- kestrel's recent blocks"; api "$API/tenants/kestrel/blocks?limit=3" | show

echo "== 2. validate a policy with a typo (guardrail: instead of guardrails:)"
api -X POST "$API/policies/validate" -H "Content-Type: application/json" \
  -d '{"tenant": "kestrel", "yaml": "version: 1\nguardrail:\n  level: strict\n"}' | show

echo "== 3. verify kestrel's audit chain over the API"
api -X POST "$API/tenants/kestrel/audit/verify" | show

echo "== 4. a tenant key on the admin API"
status=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TENANT_KEY" "$API/whoami")
echo "  HTTP $status (refused like no key at all)"

echo "== 5. the console (read-only): $GATEWAY/console/"
echo "  log in with this admin key (shown once): $ADMIN_KEY"
echo "  revoke it when done: docker compose exec gateway doorway admin-keys revoke ${ADMIN_KEY:0:12}"
