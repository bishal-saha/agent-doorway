# Agent Doorway
[![CI](https://github.com/bishal-saha/agent-doorway/actions/workflows/ci.yml/badge.svg)](https://github.com/bishal-saha/agent-doorway/actions/workflows/ci.yml)
**Every AI call comes through one door: checked, metered and on the record.**

## The problem

Companies now have many apps and agents calling LLM providers and MCP tools directly, each with its
own keys, no shared spending limits, no consistent safety checks and no reliable record of who did
what. Agent Doorway is a self-hostable control plane that sits in front of those calls and enforces
identity, policy, budgets, reliability and audit on every one of them.

It is a **reference implementation**, not a product competitor: every design decision is written
down (see [`docs/adr/`](docs/adr/)) and, where possible, backed by a published measurement.

> **Status:** phases 1–9 of 10 built: the gateway, policies, tools and MCP, budgets, the audit
> log, observability, the admin API and console, and the evidence (load test, live run, Helm).
> Phase 10 is the write-up; see the roadmap below.

## Demo

![A 60-second demo: the quick start, a team reaching its budget, and a tampered audit log caught](docs/demo.gif)

The GIF is recorded with `make gif` from this repository (see `demo/record-gif.sh`). Until it is
recorded, run the scenarios yourself: every `make demo-*` below prints what happened and points at
the Grafana panel that shows it.

## Quick start

Requires Docker. No provider API key needed: the built-in `mock` model answers every request.

```bash
docker compose up -d --build --wait     # Postgres, Redis, migrations, gateway
docker compose exec gateway doorway tenants create acme --name "Acme Ltd"
docker compose exec gateway doorway teams create acme support
# -T: no terminal, so only the key (stdout) is captured, not the messages (stderr)
KEY=$(docker compose exec -T gateway doorway keys create acme support --name demo)

curl localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model": "mock", "messages": [{"role": "user", "content": "Where is my order?"}]}'

docker compose down -v
```

The key is printed once and only its sha256 hash is stored. `doorway keys list acme` shows
prefixes; `doorway keys revoke <prefix>` stops a key on its next request.

## Architecture

One Python service with Postgres and Redis, between your apps and agents and the providers and
tools they call. Every call is authenticated, rate limited, checked against the tenant's policy
and budget, written to an append-only audit chain, dispatched with retries and fallbacks, and
metered. See [docs/architecture.md](docs/architecture.md) for the diagram and the request path,
and [docs/threat-model.md](docs/threat-model.md) for what it defends against.

## Features

### Use it from the official SDKs

Change the base URL and the key; nothing else.

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key=KEY)
client.chat.completions.create(model="mock", messages=[{"role": "user", "content": "hi"}])
```

```python
from anthropic import Anthropic

client = Anthropic(base_url="http://localhost:8080", api_key=KEY)
client.messages.create(model="mock", max_tokens=100, messages=[{"role": "user", "content": "hi"}])
```

Both support `stream=True`. Models named `claude-*` go to Anthropic when `ANTHROPIC_API_KEY` is
set; other names go to an OpenAI-compatible server when `OPENAI_API_KEY` or
`DOORWAY_OPENAI_BASE_URL` is set, in your shell or a `.env` file; Compose passes them to the
gateway (see [`.env.example`](.env.example)). Images are not supported yet: requests
with them are refused with a clear 400.

### Reliability

Every request goes through retries (full-jitter backoff), an ordered fallback chain and a
circuit breaker per target (provider and model); keys and tenants have token-bucket rate limits (429 with
`Retry-After`). Breaker and rate-limit state live in Redis, shared by all replicas; if Redis is
down the gateway fails open. See [ADR 0004](docs/adr/0004-reliability.md).

Try a provider outage with no keys at all: the mock fails on purpose for `mock-error-<status>`.

```bash
# in .env: DOORWAY_MODEL_ROUTES={"smart": ["mock-error-503", "mock"]}
docker compose up -d --build --wait
curl -si localhost:8080/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "smart", "messages": [{"role": "user", "content": "hi"}]}' | grep -i x-doorway
# x-doorway-model: mock
# x-doorway-provider: mock
# x-doorway-attempts: 4
```

After a few such requests the breaker for the failing target opens, and it is skipped at once.

### Policies and guardrails

Each tenant has a YAML policy: which models its teams may use, the guardrail level for prompt
injection (`off`, `standard` flags, `strict` refuses), PII redaction before a request leaves the
gateway (cards and IBANs checksum-validated, emails, international phone numbers) and its own rate
limits. Policies hot-reload; a broken edit keeps the last good version. See
[ADR 0005](docs/adr/0005-policy-and-guardrails.md) and the demo files in [`policies/`](policies/).

```bash
docker compose up -d --build --wait
make demo-2      # scenario 2: one injection attempt, a standard and a strict tenant
# == kestrel: injection attempt
#   HTTP/1.1 200 OK
#   x-doorway-guardrail: flagged
#   x-doorway-rules: injection.ignore_instructions
# == kestrel-strict: injection attempt
#   HTTP/1.1 400 Bad Request
#   error: Blocked by policy: rule injection.ignore_instructions (guardrail level strict).
uv run doorway policy check policies/*.yaml   # validate policy files; exits 1 on any error
```

The heuristics are one layer, not a promise to stop every injection; tool access is enforced
server-side from phase 5.

### Tool calling

Clients can declare tools and send tool results through both API shapes, streaming or not. Every
tool call a model makes is checked before the client sees it: the tool must have been declared, its
arguments must match the tool's JSON Schema, and the team's policy must allow it (otherwise a 502
naming the rule). Tool results are scanned for prompt injection (flag only) and PII is redacted in
them. See [ADR 0006](docs/adr/0006-tool-calling.md).

```bash
docker compose up -d --build --wait
./demo/tool-call.sh   # the mock calls a tool, gets the result, then two refusals
# == 3. the model calls it with bad arguments
#   HTTP/1.1 502 Bad Gateway
#   x-doorway-rules: output.tool_arguments
#   error: Blocked by policy: rule output.tool_arguments.
```

The mock provider calls a declared tool when a message contains `/tool <name> <json-object>`, so
tool flows need no API key.

### MCP tools through the gateway

Agents reach their tenant's MCP servers at `/v1/mcp/<server>` with any MCP client. They see only
their team's tools; a hidden tool called by name is refused and never forwarded. Arguments are
checked, each server has a timeout, and a write retried with the same `_meta["idempotency-key"]`
runs once. Upstream URLs come from the tenant policy (`mcp_servers:`), and the gateway refuses to
connect to internal or cloud-metadata addresses unless the operator allowlists them. See
[ADR 0007](docs/adr/0007-mcp-proxy-and-egress.md).

```bash
docker compose up -d --build --wait
make demo-3       # scenario 3: per-team tool lists, a refused call, an egress refusal
# == support team: a hidden tool, called by name
#   HTTP 200 is_error: Tool 'refunds.issue' is not allowed for team kestrel/support.
make demo-agent   # a Kestrel agent: model (mock) and tools, all through the gateway
#    refund ledger: 0 -> 1 (one refund, not two)
```

### Usage, cost and budgets

Every model call leaves a usage record: tenant, team, key, model, tokens and cost. Prices come from
a versioned price table in which every real price cites the provider's pricing page and the date
it was read. Money is exact: integer micro-dollars, never a float. Send `X-Task-Id` to group the
calls of one task; JSON responses carry `X-Doorway-Cost`. A team can have a monthly budget in its
policy (`budget: {monthly_usd, warn_at}`): near it, responses carry `X-Doorway-Budget: warning`;
at it, calls are refused with a 402. See [ADR 0008](docs/adr/0008-metering-and-budgets.md).

```bash
make demo-5       # scenario 5: the budgeted team gets a warning, then a 402; cost per task
#   call 3: HTTP 200  cost $0.018000  budget warning; used=72%
#   call 4: HTTP 402  Team kestrel/budgeted has used its monthly budget of $0.05.
docker compose exec gateway doorway usage report --tenant kestrel --by task
docker compose exec gateway doorway usage task --tenant kestrel <task-id>
```

### Audit log and body capture

Every call leaves rows in a hash chain per tenant: who called which model or tool, what the gateway
decided and why, tokens, cost and latency, and the **sha256 of the prompt and response, never their
text**. The start row is written before the model is called; if the audit log can't be written,
the call isn't made (a 503). The gateway also signs each chain's head with an Ed25519 key kept out
of the database, so `doorway audit verify` detects an edited row and a full rewrite alike.
Tenants can opt into keeping text (`bodies: {capture: redacted | full, retention_days}` in their
policy); kept text expires, can be erased with `doorway bodies purge`, and erasing it never breaks
verification. See [ADR 0009](docs/adr/0009-audit-log-and-body-capture.md).

```bash
make demo-6       # scenario 6: edit a row, then rewrite the whole chain; verify catches both
#   PROBLEM seq 2: hash_mismatch (the row changed after it was written)
#   PROBLEM seq 6: checkpoint_mismatch (the chain was rewritten: this row's hash differs from the signed one)
make demo-7       # scenario 7: one ticket under capture off / redacted / full, then a purge
#   ... card [REDACTED:card] and email me at [REDACTED:email]
#   Purged 2 captured bodies for tenant kestrel-full.
docker compose exec gateway doorway audit verify --tenant kestrel
docker compose exec gateway doorway audit show --tenant kestrel --last 10
```

### Observability

Every request is traced (OpenTelemetry, exported to Tempo): the request, each provider attempt
(retries, fallbacks, breaker skips) and each MCP tool call, with GenAI attribute names from the
OpenTelemetry conventions. Send a W3C `traceparent` and the gateway continues your trace; responses
carry `X-Doorway-Trace-Id`. Prometheus metrics cover traffic, latency, providers, breakers, tokens,
cost, policy decisions, tool calls and audit or usage write failures, on their own port. Two Grafana
dashboards, **Ops** and **Spend & Safety**, are provisioned. Telemetry never carries prompt text,
arguments or keys, and its labels never take client-chosen values. See
[ADR 0010](docs/adr/0010-observability.md).

```bash
make demo-agent   # one agent ticket = one trace: gateway -> provider -> tool
make demo-4       # scenario 4: a failing target, fallbacks, then its breaker opens
# Grafana (read-only, local): http://localhost:3000 -> dashboards "Ops" and "Spend & Safety"
```

### Admin API and console

Everything an operator does is one service layer, used by three clients: the `doorway` CLI, a JSON
**admin API** at `/admin/api/v1` (in the OpenAPI spec at `/docs`), and a read-only **console** at
`/console` (server-rendered, htmx, Pico CSS). Both are protected by **admin keys**, a separate
scope from tenant keys, made with `doorway admin-keys create <name>`. Creating or revoking a key
and applying a policy are written to the tenant's audit log. See
[ADR 0011](docs/adr/0011-admin-api-and-console.md).

```bash
make demo-admin   # an admin key, then the admin API: tenants, keys, budgets, blocks, a policy check,
                  # an audit verify; a tenant key refused; the console's address and login
```

Console pages: tenants; a tenant's teams and keys; usage this month (live); budgets; recent
blocks; the audit log with a "Verify the chain" button.

## Docs

- [Architecture](docs/architecture.md): components, the request path, the data, the ADRs
- [Threat model](docs/threat-model.md): assets, trust boundaries, mitigations and their tests
- [Policies](docs/policies.md): every field of a tenant's policy file
- [Benchmarks](docs/benchmarks.md): the load test, how to run it, and its results
- [Decisions](docs/adr/): one ADR per design decision
- [Helm chart](deploy/helm/agent-doorway/README.md): installing on Kubernetes

## Development

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12.

```bash
uv sync                 # install dependencies
make check              # lint, format check, mypy (strict), unit tests
make test-integration   # tests against real Postgres and Redis containers (needs Docker)
uv run doorway db upgrade   # create the tables (needs a reachable Postgres)
uv run doorway serve    # run the gateway locally on :8080
```

Configuration is read from `DOORWAY_*` environment variables; see [`.env.example`](.env.example).
Design decisions are recorded in [`docs/adr/`](docs/adr/) (0003 explains the canonical chat model).

## Roadmap

1. **Skeleton:** package, config, health checks, Compose, hardened CI, ADRs
2. **Core proxy:** tenants, hashed API keys, OpenAI- and Anthropic-compatible endpoints, streaming
3. **Reliability:** retries, fallback chains, circuit breakers, rate limiting
4. **Policy and guardrails:** per-tenant YAML policies, model lists per team, injection and PII checks
5. **Tools:** tool calling through the gateway, MCP tool proxy, tool allowlists, argument validation,
   egress (SSRF) policy, timeouts, idempotency
6. **Metering and audit:** usage records, cited prices, budgets, cost per task (6a); hash-chained
   audit log, signed checkpoints, body capture levels with retention and purge (6b)
7. **Observability:** OpenTelemetry traces (gateway -> provider -> tool), Prometheus metrics, Ops and Spend & Safety dashboards
8. **Admin API and console:** JSON admin API (OpenAPI, admin keys) plus a read-only HTMX console
9. **Demo and proof:** Kestrel Outfitters demo agent, scenario scripts, load test, Helm chart
10. **Write-up**

## Security

See [SECURITY.md](SECURITY.md) for how to report a vulnerability and the supply-chain measures.

## Licence

[MIT](LICENSE) © 2026 Bishal Saha
