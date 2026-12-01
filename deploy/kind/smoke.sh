#!/usr/bin/env bash
# `make kind-smoke`: install the Helm chart into a throwaway kind cluster and check it works.
#
#   1. a kind cluster, the gateway image built here and loaded into it;
#   2. test-only Postgres and Redis (deploy/kind/deps.yaml) and the Secret the chart reads;
#   3. `helm install --wait` (the migration hook Job runs first);
#   4. /readyz, one mock chat call with a key made inside the pod, and `doorway audit verify`;
#   5. the cluster is deleted (KEEP=1 keeps it).
# Needs `make tools` (kind, kubectl, helm) and Docker.
set -euo pipefail

BIN=.tools/bin
CLUSTER=${CLUSTER:-doorway-smoke}
for tool in kind kubectl helm; do
  [ -x "$BIN/$tool" ] || { echo "$tool not found: run make tools first" >&2; exit 2; }
done
k() { "$BIN/kubectl" --context "kind-$CLUSTER" "$@"; }
cleanup() { [ "${KEEP:-}" = "1" ] || "$BIN/kind" delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

echo "== cluster and image"
"$BIN/kind" create cluster --name "$CLUSTER" --wait 120s >/dev/null
docker build -q -t agent-doorway:smoke . >/dev/null
"$BIN/kind" load docker-image agent-doorway:smoke --name "$CLUSTER" >/dev/null

echo "== test-only Postgres and Redis"
k apply -f deploy/kind/deps.yaml >/dev/null
k rollout status deploy/postgres deploy/redis --timeout=180s >/dev/null
k create secret generic agent-doorway \
  --from-literal=database-url='postgresql+asyncpg://doorway:doorway@postgres:5432/doorway' \
  --from-literal=redis-url='redis://redis:6379/0' \
  --from-literal=console-secret="$(openssl rand -hex 32)" >/dev/null

echo "== helm install"
"$BIN/helm" --kube-context "kind-$CLUSTER" install doorway deploy/helm/agent-doorway \
  --set image.repository=agent-doorway --set image.tag=smoke --wait --timeout 5m >/dev/null
doorway() { k exec deploy/doorway-agent-doorway -- doorway "$@"; }

echo "== checks"
doorway tenants create smoke --name Smoke >/dev/null
doorway teams create smoke support >/dev/null
KEY=$(doorway keys create smoke support --name smoke 2>/dev/null)
k port-forward svc/doorway-agent-doorway 18080:8080 >/dev/null 2>&1 &
FORWARD=$!
trap 'kill $FORWARD 2>/dev/null || true; cleanup' EXIT
for _ in $(seq 1 30); do curl -sf localhost:18080/readyz >/dev/null && break; sleep 1; done
ready=$(curl -s -o /dev/null -w '%{http_code}' localhost:18080/readyz)
echo "  readyz: $ready"
[ "$ready" = 200 ] || { echo "readyz is not 200" >&2; exit 1; }
chat=$(curl -s -o /dev/null -w '%{http_code}' localhost:18080/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model": "mock", "messages": [{"role": "user", "content": "hello"}]}')
echo "  chat:   $chat"
[ "$chat" = 200 ] || { echo "the chat call is not 200" >&2; exit 1; }
doorway audit verify --tenant smoke 2>&1 | sed 's/^/  /'
