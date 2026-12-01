#!/usr/bin/env bash
# Scenario 7: body capture levels, and erasure that leaves the audit log provable.
#
#   the same support ticket (with an email address and a test card number) goes through three
#   tenants whose policies capture bodies "off" (kestrel), "redacted" (kestrel-redacted) and
#   "full" (kestrel-full); every audit row holds only hashes, and the captured text differs;
#   then the full tenant's bodies for the task are purged, and `doorway audit verify` stays OK.
#
# Needs the Compose stack (docker compose up -d --wait); mock provider, no API key.
set -euo pipefail

GATEWAY=${GATEWAY_URL:-http://localhost:8080}
doorway() { docker compose exec -T gateway doorway "$@"; }

TASK="scenario-7-$(date -u +%Y%m%dT%H%M%S)"
TICKET="Please refund order KO-100234 to card 4242 4242 4242 4242 and email me at jo@example.com"
BODY="{\"model\": \"mock\", \"messages\": [{\"role\": \"user\", \"content\": \"$TICKET\"}]}"

for tenant in kestrel kestrel-redacted kestrel-full; do
  doorway tenants create "$tenant" --name "Kestrel Outfitters ($tenant)" >/dev/null 2>&1 || true
  doorway teams create "$tenant" support >/dev/null 2>&1 || true
  KEY=$(doorway keys create "$tenant" support --name scenario-7 2>/dev/null) || {
    echo "Could not create an API key. Is the stack up? Try: docker compose up -d --wait" >&2
    exit 1
  }
  status=$(curl -s -o /dev/null -w '%{http_code}' "$GATEWAY/v1/chat/completions" \
    -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
    -H "X-Task-Id: $TASK" -d "$BODY")
  echo "== tenant $tenant: HTTP $status (task $TASK)"
  echo "-- audit rows (metadata and hashes only)"
  doorway audit show --tenant "$tenant" --task-id "$TASK" | sed 's/^/  /'
  echo "-- captured bodies"
  doorway bodies show --tenant "$tenant" --task-id "$TASK" | sed 's/^/  /'
done

echo "== sign the full tenant's chain, erase its bodies for this task, then verify its audit log"
doorway audit checkpoint --tenant kestrel-full | sed 's/^/  /'
doorway bodies purge --tenant kestrel-full --task-id "$TASK" | sed 's/^/  /'
doorway bodies show --tenant kestrel-full --task-id "$TASK" | sed 's/^/  /'
doorway audit verify --tenant kestrel-full 2>&1 | sed 's/^/  /'

echo "Grafana: none. Captured bodies are never metrics; doorway bodies show is the only view."
