#!/usr/bin/env bash
# `make live-run`: one Kestrel support ticket through the gateway against a real Claude model.
#
# Opt-in (design §9 Q2): needs ANTHROPIC_API_KEY in the environment or in .env (never in the repo,
# never printed). The `live` tenant has a hard monthly budget (policies/live.yaml, USD 10 by
# default) that the gateway enforces itself; the script refuses to run without one. The model is
# the cheapest flat-priced Claude model in the price table (`doorway prices cheapest`). The result
# (model, date, script, the task's cost, the budget) goes to results/live-run-<date>.md.
set -euo pipefail

ENV_FILE=${ENV_FILE:-.env}
POLICY=${LIVE_POLICY:-policies/live.yaml}
RESULTS_DIR=${RESULTS_DIR:-results}
GATEWAY=${GATEWAY_URL:-http://localhost:8080}

has_key() {
  [ -n "${ANTHROPIC_API_KEY:-}" ] && return 0
  [ -f "$ENV_FILE" ] && grep -Eq '^ANTHROPIC_API_KEY=.+' "$ENV_FILE"
}
if ! has_key; then
  echo "No ANTHROPIC_API_KEY (environment or $ENV_FILE). The live run is opt-in; see docs." >&2
  exit 2
fi
BUDGET=$(python3 -c '
import sys, yaml
team = (yaml.safe_load(open(sys.argv[1])).get("teams") or {}).get("agent") or {}
print((team.get("budget") or {}).get("monthly_usd", ""))' "$POLICY")
if [ -z "$BUDGET" ]; then
  echo "$POLICY gives the live tenant no budget: refusing to run without a hard cap." >&2
  exit 2
fi

doorway() { docker compose exec -T gateway doorway "$@"; }
# Re-create the gateway so it picks up the key from the environment or .env (Compose passes it).
docker compose up -d --wait gateway >/dev/null
# The gateway enforces its own copy of the policy (a volume), not this file: apply this file, then
# read back what the gateway holds, before any key or call. A mismatch is a refusal.
doorway policy apply live /dev/stdin < "$POLICY" >/dev/null
ENFORCED=$(docker compose exec -T gateway cat /etc/doorway/policies/live.yaml)
if [ "$ENFORCED" != "$(cat "$POLICY")" ]; then
  echo "The gateway's live policy differs from $POLICY: refusing (its budget may not be yours)." >&2
  exit 2
fi
sleep "${LIVE_RELOAD_WAIT:-3}"  # the policy store reloads a changed file within 2 s
MODEL=$(doorway prices cheapest --provider anthropic)
doorway tenants create live --name "Live run" >/dev/null 2>&1 || true
doorway teams create live agent >/dev/null 2>&1 || true
KEY=$(doorway keys create live agent --name live-run 2>/dev/null)
TASK="live-$(date -u +%Y%m%dT%H%M%S)"
echo "== live run: model $MODEL, budget USD $BUDGET a month, task $TASK"
DOORWAY_SUPPORT_KEY="$KEY" DOORWAY_FINANCE_KEY="$KEY" KESTREL_ORDER="${KESTREL_ORDER:-O-0000001}" \
  LIVE_MODEL="$MODEL" LIVE_TASK="$TASK" GATEWAY_URL="$GATEWAY" \
  uv run python demo/kestrel_agent.py
USAGE=$(doorway usage task --tenant live "$TASK")
echo "$USAGE"

mkdir -p "$RESULTS_DIR"
OUT="$RESULTS_DIR/live-run-$(date -u +%Y-%m-%d).md"
{
  echo "# Live run, $(date -u +%Y-%m-%d)"
  echo
  echo "- Script: demo/live-run.sh (one Kestrel support ticket through the gateway)"
  echo "- Model: $MODEL"
  echo "- Budget: USD $BUDGET a month on the live tenant (enforced by the gateway)"
  echo "- Task: $TASK"
  echo
  echo '```'
  echo "$USAGE"
  echo '```'
} > "$OUT"
echo "Written to $OUT."
