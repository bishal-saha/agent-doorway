# Agent Doorway

[![CI](https://github.com/bishal-saha/agent-doorway/actions/workflows/ci.yml/badge.svg)](https://github.com/bishal-saha/agent-doorway/actions/workflows/ci.yml)

**Every AI call comes through one door: checked, metered and on the record.**

Companies now have many apps and agents calling LLM providers and MCP tools directly, each with its
own keys, no shared spending limits, no consistent safety checks and no reliable record of who did
what. Agent Doorway is a self-hostable control plane that sits in front of those calls and enforces
identity, policy, budgets, reliability and audit on every one of them.

It is a **reference implementation**, not a product competitor: every design decision is written
down (see [`docs/adr/`](docs/adr/)) and, where possible, backed by a published measurement.

> **Status:** phase 1 of 10 (skeleton). The gateway starts, checks its dependencies and ships with
> CI, but does not proxy any AI traffic yet. See the roadmap below.

## Quick start

Requires Docker. No API keys needed.

```bash
docker compose up -d --build --wait
curl localhost:8080/readyz
# {"status":"ready","checks":{"postgres":"ok","redis":"ok"}}
docker compose down -v
```

## Development

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12.

```bash
uv sync                 # install dependencies
make check              # lint, format check, mypy (strict), unit tests
make test-integration   # tests against real Postgres and Redis containers (needs Docker)
uv run doorway serve    # run the gateway locally on :8080
```

Configuration is read from `DOORWAY_*` environment variables; see [`.env.example`](.env.example).

## Roadmap

1. **Skeleton:** package, config, health checks, Compose, hardened CI, ADRs
2. **Core proxy:** tenants, hashed API keys, OpenAI- and Anthropic-compatible endpoints, streaming
3. **Reliability:** retries, fallback chains, circuit breakers, rate limiting
4. **Policy and guardrails:** per-tenant YAML policies, injection and PII checks, tool allowlists
5. **MCP tool proxy:** allowlists, argument validation, timeouts, idempotency
6. **Metering and audit:** budgets, cost per task, hash-chained audit log, body capture levels
7. **Observability:** OpenTelemetry traces, Prometheus metrics, Grafana dashboards
8. **Admin API and console:** JSON admin API plus a server-rendered HTMX console
9. **Demo and proof:** Kestrel Outfitters demo agent, scenario scripts, load test, Helm chart
10. **Write-up**

## Security

See [SECURITY.md](SECURITY.md) for how to report a vulnerability and the supply-chain measures.

## Licence

[MIT](LICENSE) © 2026 Bishal Saha
