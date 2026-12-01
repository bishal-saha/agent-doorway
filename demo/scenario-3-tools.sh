#!/usr/bin/env bash
# Scenario 3: agents reach MCP tools only through the gateway, and only the tools their team may use.
#
#   support team: sees refunds.lookup, NOT refunds.issue; calling refunds.issue by name is refused
#   finance team: sees and may call refunds.issue
#   a server on an internal address the operator didn't allowlist: refused by the egress policy
#
# Plain JSON-RPC over curl: the endpoint is stateless, so no MCP session is needed.
# Needs the Compose stack running (docker compose up -d --wait); mock provider, no API key.
set -euo pipefail

GATEWAY=${GATEWAY_URL:-http://localhost:8080}
doorway() { docker compose exec -T gateway doorway "$@"; }

key_for() {  # $1 tenant, $2 team
  doorway tenants create "$1" --name "Kestrel Outfitters ($1)" >/dev/null 2>&1 || true
  doorway teams create "$1" "$2" >/dev/null 2>&1 || true
  doorway keys create "$1" "$2" --name scenario-3 2>/dev/null || {
    echo "Could not create an API key. Is the stack up? Try: docker compose up -d --wait" >&2
    exit 1
  }
}

mcp() {  # $1 key, $2 server, $3 method, $4 params (JSON); prints the status and a short summary
  local body
  body=$(mktemp)
  local status
  status=$(curl -s -o "$body" -w '%{http_code}' "$GATEWAY/v1/mcp/$2" \
    -H "Authorization: Bearer $1" -H "Content-Type: application/json" \
    -H "Accept: application/json, text/event-stream" \
    -d "{\"jsonrpc\": \"2.0\", \"id\": 1, \"method\": \"$3\", \"params\": $4}")
  python3 -c '
import json, sys
status, path = sys.argv[1], sys.argv[2]
data = json.load(open(path))
if "result" not in data:
    print(f"  HTTP {status}:", data.get("error", data))
    sys.exit()
result = data["result"]
if "tools" in result:
    print(f"  HTTP {status} tools:", ", ".join(sorted(t["name"] for t in result["tools"])) or "(none)")
else:
    flag = "is_error" if result.get("isError") else "ok"
    print(f"  HTTP {status} {flag}:", " ".join(result["content"][0]["text"].split())[:110])' "$status" "$body"
  rm -f "$body"
}

ORDER=$(docker compose exec -T kestrel-mcp python -c "from kestrel_mcp.orders import demo_order_ids; print(demo_order_ids()[0])")
SUPPORT=$(key_for kestrel support)
FINANCE=$(key_for kestrel finance)

echo "== support team: what it can see"
mcp "$SUPPORT" orders tools/list '{}'
mcp "$SUPPORT" refunds tools/list '{}'
echo "== support team: an allowed call"
mcp "$SUPPORT" orders tools/call "{\"name\": \"status\", \"arguments\": {\"order_id\": \"$ORDER\"}}"
echo "== support team: a hidden tool, called by name"
mcp "$SUPPORT" refunds tools/call "{\"name\": \"issue\", \"arguments\": {\"order_id\": \"$ORDER\", \"amount\": 20, \"reason\": \"x\"}}"
echo "== finance team: the same refunds server"
mcp "$FINANCE" refunds tools/list '{}'
echo "== a server name the tenant doesn't have"
mcp "$SUPPORT" payroll tools/list '{}'

echo "== egress: a tenant policy pointing at an internal service that is not allowlisted"
POLICY=$(mktemp)
cat > "$POLICY" <<'YAML'
version: 1
teams:
  ops:
    tools: ["internal.*"]
mcp_servers:
  internal:
    url: http://postgres:5432/mcp # an internal Compose service: refused at connect time
YAML
chmod 644 "$POLICY"
docker compose cp "$POLICY" gateway:/etc/doorway/policies/kestrel-lab.yaml >/dev/null 2>&1
rm -f "$POLICY"
sleep 3  # the gateway re-reads policy files every 2 s
LAB=$(key_for kestrel-lab ops)
mcp "$LAB" internal tools/call '{"name": "anything", "arguments": {}}'

echo "Grafana: Spend & Safety -> Tool calls by outcome (http://localhost:3000/d/doorway-spend-safety?viewPanel=6)"
