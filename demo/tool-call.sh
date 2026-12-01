#!/usr/bin/env bash
# Tool calling through the gateway, with the mock provider (no API key):
#
#   1. the model (mock) calls orders__lookup        -> 200, finish_reason "tool_calls"
#   2. the client sends the tool result back        -> 200, the final answer
#   3. the model calls it with a number for a string -> 502, output.tool_arguments
#   4. the client offers a tool its team may not use -> 403, teams.support.tools
#
# The mock calls a declared tool when the message contains "/tool <name> <json-object>".
# Needs the Compose stack running (docker compose up -d).
set -euo pipefail

GATEWAY=${GATEWAY_URL:-http://localhost:8080}
TOOLS='[{"type": "function", "function": {"name": "orders__lookup", "description": "Find an order",
  "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}}}]'
REFUND='[{"type": "function", "function": {"name": "refunds__issue", "parameters": {"type": "object"}}}]'

doorway() { docker compose exec -T gateway doorway "$@"; }
doorway tenants create kestrel --name "Kestrel Outfitters" >/dev/null 2>&1 || true
doorway teams create kestrel support >/dev/null 2>&1 || true
KEY=$(doorway keys create kestrel support --name tool-demo 2>/dev/null) || {
  echo "Could not create an API key. Is the stack up? Try: docker compose up -d --wait" >&2
  exit 1
}

chat() {  # $1 = JSON body; prints status, policy headers and the interesting part of the body
  local headers body
  headers=$(mktemp) body=$(mktemp)
  curl -s -o "$body" -D "$headers" "$GATEWAY/v1/chat/completions" \
    -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d "$1"
  grep -i -E '^HTTP/|^x-doorway-rules' "$headers" | tr -d '\r' | sed 's/^/  /'
  python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
if "error" in d:
    print("  error:", d["error"]["message"])
else:
    c = d["choices"][0]
    print("  finish_reason:", c["finish_reason"])
    if c["message"].get("tool_calls"):
        print("  tool_calls:", json.dumps(c["message"]["tool_calls"]))
    else:
        print("  content:", c["message"]["content"])' "$body"
  rm -f "$headers" "$body"
}

ASK='{"role": "user", "content": "Where is my order? /tool orders__lookup {\"order_id\": \"KO-100234\"}"}'
CALL='{"role": "assistant", "content": null, "tool_calls": [{"id": "call_mock_1", "type": "function",
  "function": {"name": "orders__lookup", "arguments": "{\"order_id\":\"KO-100234\"}"}}]}'
RESULT='{"role": "tool", "tool_call_id": "call_mock_1", "content": "KO-100234 shipped on Monday"}'
BAD='{"role": "user", "content": "/tool orders__lookup {\"order_id\": 100234}"}'

echo "== 1. the model calls a tool"
chat "{\"model\": \"mock\", \"messages\": [$ASK], \"tools\": $TOOLS}"
echo "== 2. the tool result goes back"
chat "{\"model\": \"mock\", \"messages\": [$ASK, $CALL, $RESULT], \"tools\": $TOOLS}"
echo "== 3. the model calls it with bad arguments"
chat "{\"model\": \"mock\", \"messages\": [$BAD], \"tools\": $TOOLS}"
echo "== 4. a tool the support team may not use"
chat "{\"model\": \"mock\", \"messages\": [$ASK], \"tools\": $REFUND}"
