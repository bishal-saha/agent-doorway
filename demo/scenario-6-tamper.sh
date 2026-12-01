#!/usr/bin/env bash
# Scenario 6: tampering with the audit log is detected.
#
#   1. a fresh tenant makes three calls; its chain head is signed (a checkpoint, outside Postgres);
#      `doorway audit verify` says OK;
#   2. a database superuser edits one row (triggers off, past the append-only guard): verify names
#      the row (hash_mismatch) and exits 1;
#   3. the same superuser recomputes every hash so the chain looks intact again: the chain checks
#      pass, but the signed checkpoint doesn't match (checkpoint_mismatch), exit 1.
#
# Each run uses a new tenant, so the scenario can be repeated; the tampered chains stay broken
# (that is the point). Needs the Compose stack (docker compose up -d --wait); mock, no API key.
set -euo pipefail

GATEWAY=${GATEWAY_URL:-http://localhost:8080}
doorway() { docker compose exec -T gateway doorway "$@"; }
psql() { docker compose exec -T postgres psql -U doorway -d doorway -v ON_ERROR_STOP=1 -qAt "$@"; }

TENANT="tamper-$(date -u +%Y%m%d%H%M%S)"
doorway tenants create "$TENANT" --name "Tamper demo" >/dev/null
doorway teams create "$TENANT" support >/dev/null
KEY=$(doorway keys create "$TENANT" support --name scenario-6 2>/dev/null) || {
  echo "Could not create an API key. Is the stack up? Try: docker compose up -d --wait" >&2
  exit 1
}

echo "== 1. tenant $TENANT makes three calls; the chain head is signed"
for call in 1 2 3; do
  status=$(curl -s -o /dev/null -w '%{http_code}' "$GATEWAY/v1/chat/completions" \
    -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
    -H "X-Task-Id: scenario-6" \
    -d '{"model": "mock", "messages": [{"role": "user", "content": "where is my order"}]}')
  echo "  call $call: HTTP $status"
done
doorway audit checkpoint --tenant "$TENANT" | sed 's/^/  /'
doorway audit verify --tenant "$TENANT" 2>&1 | sed 's/^/  /'

echo "== 2. a superuser edits row 2 (the first call's end row): 7 output tokens become 107"
psql -c "SET session_replication_role = replica;
  UPDATE audit_events SET output_tokens = output_tokens + 100
  WHERE tenant_id = (SELECT id FROM tenants WHERE slug = '$TENANT') AND seq = 2;" >/dev/null
set +e
doorway audit verify --tenant "$TENANT" 2>&1 | sed 's/^/  /'
echo "  exit code: ${PIPESTATUS[0]}"
set -e

echo "== 3. the superuser recomputes every hash, so the chain looks intact again"
docker compose exec -T gateway python - "$TENANT" < demo/rewrite_chain.py
set +e
doorway audit verify --tenant "$TENANT" 2>&1 | sed 's/^/  /'
echo "  exit code: ${PIPESTATUS[0]}"
set -e

echo "Grafana: none. The audit log is checked by doorway audit verify, not by a dashboard."
