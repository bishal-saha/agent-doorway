#!/usr/bin/env bash
# Scenario 5: a team's monthly budget, and what one task cost.
#
#   the kestrel/budgeted team has $0.05 a month (policies/kestrel.yaml), warned from 50 % used;
#   each mock call below costs $0.018 at the mock's demo prices (not real prices), so
#   calls 1-2 pass, call 3 carries X-Doorway-Budget: warning, call 4 is refused with a 402;
#   every call carries the same X-Task-Id, and `doorway usage task` adds them up.
#
# Budgets are per calendar month (UTC) and stored, so a second run this month is refused from its
# first call: that is the budget working. `docker compose down -v` starts again from zero.
# Needs the Compose stack running (docker compose up -d --wait); mock provider, no API key.
set -euo pipefail

GATEWAY=${GATEWAY_URL:-http://localhost:8080}
doorway() { docker compose exec -T gateway doorway "$@"; }

doorway tenants create kestrel --name "Kestrel Outfitters" >/dev/null 2>&1 || true
doorway teams create kestrel budgeted >/dev/null 2>&1 || true
KEY=$(doorway keys create kestrel budgeted --name scenario-5 2>/dev/null) || {
  echo "Could not create an API key. Is the stack up? Try: docker compose up -d --wait" >&2
  exit 1
}
TASK="scenario-5-$(date -u +%Y%m%dT%H%M%S)"
BODY='{"model": "mock", "messages": [{"role": "user", "content": "where is my order"}]}'

echo "== the budgeted team calls the model until its budget stops it (task $TASK)"
for call in 1 2 3 4 5 6; do
  headers=$(mktemp)
  body=$(mktemp)
  status=$(curl -s -D "$headers" -o "$body" -w '%{http_code}' "$GATEWAY/v1/chat/completions" \
    -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
    -H "X-Task-Id: $TASK" -d "$BODY")
  python3 -c '
import json, sys
call, status, headers_path, body_path = sys.argv[1:]
headers = {}
for line in open(headers_path):
    name, _, value = line.partition(":")
    headers[name.strip().lower()] = value.strip()
if status == "200":
    cost = headers.get("x-doorway-cost", "?")
    line = f"  call {call}: HTTP {status}  cost ${cost}"
    if "x-doorway-budget" in headers:
        line += "  budget " + headers["x-doorway-budget"]
    print(line)
else:
    message = json.load(open(body_path))["error"]["message"]
    print(f"  call {call}: HTTP {status}  {message}")' \
    "$call" "$status" "$headers" "$body"
  rm -f "$headers" "$body"
  [ "$status" = "402" ] && break
done

echo "== usage this month by task, team kestrel/budgeted"
doorway usage report --tenant kestrel --team budgeted --by task --since "$(date -u +%Y-%m-01)"
echo "== what this run's task cost"
doorway usage task --tenant kestrel "$TASK"

echo "Grafana: Spend & Safety -> Budget warnings by team (http://localhost:3000/d/doorway-spend-safety?viewPanel=4) and Cost by tenant and team (http://localhost:3000/d/doorway-spend-safety?viewPanel=1)"
