# Architecture

Agent Doorway is one Python service (FastAPI) with Postgres and Redis, sitting between AI clients
and the providers and tools they call (ADR 0002).

```mermaid
flowchart LR
  subgraph clients[Clients]
    sdk[Apps and agents<br/>OpenAI / Anthropic SDKs, MCP clients]
    ops[Operators<br/>CLI, admin API, console]
  end
  subgraph gateway[Agent Doorway]
    api[Chat endpoints<br/>/v1/chat/completions, /v1/messages]
    mcp[MCP proxy<br/>/v1/mcp/&lt;server&gt;]
    admin[Admin API /admin/api/v1<br/>Console /console]
    core[Auth, rate limits, policy,<br/>budgets, audit, metering]
    disp[Dispatcher<br/>retries, fallback, breakers]
  end
  pg[(Postgres<br/>tenants, keys, usage,<br/>audit chain, bodies)]
  redis[(Redis<br/>rate limits, breakers,<br/>spend, idempotency)]
  prov[Providers<br/>Anthropic, OpenAI-compatible, mock]
  tools[Upstream MCP servers]
  obs[Tempo, Prometheus, Grafana]
  sdk --> api & mcp
  ops --> admin
  api --> core --> disp --> prov
  mcp --> core
  mcp --> tools
  core --> pg & redis
  admin --> pg
  gateway -.traces, metrics.-> obs
```

## The path of one chat call

1. **Authentication** (`api/auth.py`): a tenant API key, stored as its sha256 hash (ADR 0003).
2. **Rate limits** (`api/ratelimit.py`): Redis token buckets per key and per tenant (ADR 0004).
3. **Policy** (`api/policy.py`): the model allowlist, declared tools, injection checks and PII
   redaction from the tenant's policy file (ADR 0005, 0006).
4. **Budget** (`api/metering.py`): a team over its monthly budget gets a 402 (ADR 0008).
5. **Audit start** (`api/audit.py`): `call.start` is written to the tenant's hash chain; if it
   can't be, the call is refused with a 503 (fail closed, ADR 0009).
6. **Dispatch** (`reliability/dispatch.py`): retries, the fallback chain and circuit breakers
   (ADR 0004).
7. **Metering** (`api/metering.py`): a usage record with tokens and cost, written as soon as the
   provider has answered, so a call the gateway then blocks is still recorded (ADR 0008).
8. **Output checks** (`api/output.py`): tool calls must be declared, match their schema and be
   allowed for the team, before the client sees them (ADR 0006).
9. **Audit end**: `call.end` with the hashes of the bytes exchanged (ADR 0009).

Telemetry wraps all of it: a server span per request, a span per provider attempt and per tool
call, and Prometheus metrics on their own port (ADR 0010). MCP tool calls take a similar path
through the MCP proxy, with the egress policy guarding every connection (ADR 0007).

## Data

| Table | Holds |
|---|---|
| `tenants`, `teams`, `api_keys` | Who may call; keys as sha256 hashes |
| `admin_keys` | Keys for the admin API and console, a separate scope (ADR 0011) |
| `usage_records` | One row per model call: tokens, cost in micro-dollars, task id |
| `audit_events`, `audit_heads` | The append-only hash chain per tenant and its head (ADR 0009) |
| `captured_bodies` | Prompt and response text, only for tenants that opt in, with expiry |

Redis holds only state that may be lost: rate-limit buckets, breaker state, the spend counter
(re-seeded from Postgres) and MCP idempotency records. Policies are YAML files; signed audit
checkpoints are JSONL files outside the database.

## Decisions

| ADR | Decision |
|---|---|
| [0001](adr/0001-record-architecture-decisions.md) | Record decisions as ADRs |
| [0002](adr/0002-single-deployable-python-stack.md) | One Python deployable |
| [0003](adr/0003-canonical-chat-model.md) | One canonical chat model behind both API shapes |
| [0004](adr/0004-reliability.md) | Retries, fallback, breakers, rate limits; fail open on Redis |
| [0005](adr/0005-policy-and-guardrails.md) | Per-tenant YAML policies and guardrails |
| [0006](adr/0006-tool-calling.md) | Tool calling with checked output |
| [0007](adr/0007-mcp-proxy-and-egress.md) | The MCP proxy and the egress policy |
| [0008](adr/0008-metering-and-budgets.md) | Metering, a cited price table, budgets |
| [0009](adr/0009-audit-log-and-body-capture.md) | The audit hash chain, checkpoints, body capture |
| [0010](adr/0010-observability.md) | Traces, metrics, dashboards |
| [0011](adr/0011-admin-api-and-console.md) | The admin API and console |
| [0012](adr/0012-delivery-and-evidence.md) | Load test, live run, Helm, and where numbers come from |
