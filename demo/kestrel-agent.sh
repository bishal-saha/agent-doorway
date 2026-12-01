#!/usr/bin/env bash
# Runs demo/kestrel_agent.py against the Compose stack: creates a support key and a finance key,
# picks a real demo order id, then starts the agent. Mock provider, no API key.
set -euo pipefail
doorway() { docker compose exec -T gateway doorway "$@"; }
key_for() {
  doorway tenants create kestrel --name "Kestrel Outfitters" >/dev/null 2>&1 || true
  doorway teams create kestrel "$1" >/dev/null 2>&1 || true
  doorway keys create kestrel "$1" --name agent-demo 2>/dev/null || {
    echo "Could not create an API key. Is the stack up? Try: docker compose up -d --wait" >&2
    exit 1
  }
}
export DOORWAY_SUPPORT_KEY DOORWAY_FINANCE_KEY KESTREL_ORDER
DOORWAY_SUPPORT_KEY=$(key_for support)
DOORWAY_FINANCE_KEY=$(key_for finance)
KESTREL_ORDER=$(docker compose exec -T kestrel-mcp python -c "from kestrel_mcp.orders import demo_order_ids; print(demo_order_ids()[0])")
uv run python demo/kestrel_agent.py

echo "Grafana: Ops -> Recent traces (http://localhost:3000/d/doorway-ops?viewPanel=10); cost per task is not a panel (a task id is not a metric label): doorway usage task --tenant kestrel <task-id>"
