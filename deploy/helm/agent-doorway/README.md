# Agent Doorway Helm chart

Installs the gateway on Kubernetes. **Postgres and Redis are not included**: point the chart at
your own through an existing Secret.

```bash
kubectl create secret generic agent-doorway \
  --from-literal=database-url='postgresql+asyncpg://USER:PASSWORD@HOST:5432/DB' \
  --from-literal=redis-url='redis://HOST:6379/0' \
  --from-literal=console-secret="$(openssl rand -hex 32)"
helm install doorway deploy/helm/agent-doorway --set image.repository=<your registry>/agent-doorway
```

- **Migrations** run as a `pre-install,pre-upgrade` hook Job (`doorway db upgrade`).
- **Pods** run as user 10001, non-root, on a read-only root filesystem with no capabilities.
- **Policies** come from `values.policies` (a ConfigMap mounted read-only), so manage them in
  your values. Applying one over the admin API answers 503 on this read-only volume.
- **Audit checkpoints:** set `auditSigning.existingSecret` to a Secret holding `audit.pem`
  (`doorway audit keygen`). The default checkpoint directory is an `emptyDir`; mount durable
  storage that the database administrators can't write for production (ADR 0009).
- **Metrics:** `metrics.enabled=true` opens port 9464 on the pod (not on the Service).
- **Tracing:** `otel.endpoint` sends traces to an OTLP/HTTP collector.

`make kind-smoke` installs the chart into a throwaway kind cluster, with test-only Postgres and
Redis manifests (`deploy/kind/deps.yaml`), and checks it works: readiness, a mock chat call, and an
audit verify. See [ADR 0012](../../../docs/adr/0012-delivery-and-evidence.md).
