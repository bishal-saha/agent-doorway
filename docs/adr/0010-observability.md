# ADR 0010: Traces, metrics and two dashboards, with no text and bounded labels

- **Status:** Accepted
- **Date:** 2026-12-01

## Context

The gateway decides, meters and audits every call, but an operator also needs to see it working:
which calls are slow, which provider is failing, which breaker is open, what is being spent and
what the policy is blocking. Telemetry is also a classic leak: a span attribute or a metric label
is an easy place for a prompt, an argument or an API key to end up, and a client-chosen string used
as a label lets one client create unlimited time series.

## Decision

- **OpenTelemetry traces, exported over OTLP/HTTP** to `DOORWAY_OTEL_ENDPOINT` (Tempo in Compose)
  with a batch processor. Unset: no export, and the API's no-op tracer costs nothing. All spans are
  kept (no sampling) for the demo; a production deployment would sample.
- **Manual spans, no auto-instrumentation.** The gateway's upstream client is `httpx2`, which the
  instrumentation packages don't cover, and only hand-written spans can guarantee what is (and isn't)
  recorded.
- **The spans:**
  - one SERVER span per request, named `{method} {route template}` (`POST /v1/mcp/{server}`, never
    the raw path). A W3C `traceparent` from the client is continued, and a malformed one starts a
    new trace. Responses carry `X-Doorway-Trace-Id` when tracing is on.
  - one CLIENT span per provider attempt, so retries are siblings and a fallback shows which
    target answered. A target skipped by an open breaker gets a zero-length span with the outcome
    `breaker_open`. A stream's attempt span stays open until the stream ends.
  - one INTERNAL span per MCP tool call.
- **GenAI attribute names** follow the OpenTelemetry GenAI semantic conventions, read on 2026-12-01
  from `github.com/open-telemetry/semantic-conventions-genai` (`docs/gen-ai/client-inference.md` and
  `execute-tool.md`, status Development; the opentelemetry.io pages now say the conventions moved):
  - inference spans are named `{gen_ai.operation.name} {gen_ai.request.model}` (`chat smart`), kind
    CLIENT, with `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`,
    `gen_ai.response.model`, `gen_ai.usage.input_tokens` and `gen_ai.usage.output_tokens`;
  - tool spans are named `execute_tool {gen_ai.tool.name}`, kind INTERNAL, with `gen_ai.tool.name`.

  The conventions are still in development, so these names may change. Gateway-specific
  attributes use the `doorway.` prefix.
- **No text in telemetry.** Spans and labels carry names, ids, counts and outcomes only: tenant and
  team slugs, provider, served model, rule ids, the MCP server and tool name (spans only), status,
  attempt numbers, tokens and cost. Exceptions are never recorded on spans (no exception events,
  no status descriptions): an upstream's error message can echo the request; the span says only
  the error's type. Never a prompt, a response, tool
  arguments or results, or a key. A client-chosen *name* (the model asked for, a tool name) can
  appear as that name in a span, nowhere else.
- **Bounded labels.** Metric labels come only from bounded sets:
  - tenant and team slugs;
  - models from the price table and the configured fallback chains;
  - configured aliases, rule ids, the server names in the tenant's policy;
  - route templates, standard HTTP methods (anything else is `other`) and status classes.

  Anything else is `other`. Tool names and task ids are never labels, which is why cost per task
  is a CLI query (`doorway usage task`), not a panel.
- **Metrics** (Prometheus, one registry per app; histograms use `prometheus_client`'s default
  buckets):

  | Metric | Labels |
  |---|---|
  | `doorway_requests_total` | `route, method, status_class, tenant` |
  | `doorway_request_duration_seconds` | `route, method` |
  | `doorway_provider_attempts_total` | `provider, model, outcome` |
  | `doorway_provider_duration_seconds` | `provider, model` |
  | `doorway_fallbacks_total` | `requested_model` |
  | `doorway_breaker_state` | `target` (0 closed, 1 half-open, 2 open, as this process last saw it) |
  | `doorway_tokens_total` | `tenant, team, model, direction` |
  | `doorway_cost_micros_total` | `tenant, team, model` |
  | `doorway_policy_decisions_total` | `tenant, action, rule` |
  | `doorway_tool_calls_total` | `tenant, server, action` |
  | `doorway_budget_warnings_total` | `tenant, team` |
  | `doorway_audit_write_failures_total` | `kind` (start, end, refusal, body) |
  | `doorway_usage_record_failures_total` | none |

  A test keeps the dashboards and this list in step: no panel uses a metric that doesn't exist,
  and no metric is left off every panel.
- **`/metrics` on its own port** (`DOORWAY_METRICS_PORT`, 9464; 0 turns it off), bound to
  loopback by default (`DOORWAY_METRICS_HOST`), not on the API port, because its labels name
  tenants and teams. In Compose it binds inside the container and only Prometheus can reach it.
  A port that can't be opened is a warning: metrics never stop the gateway from starting.
- **Failure series exist from the start.** `doorway_audit_write_failures_total` is created at 0
  for each kind, so `increase()` sees the first failure (a series that first appears at 1 hides
  it).
- **Two provisioned dashboards:**
  - **Ops**: traffic, 5xx ratio, latency, provider attempts and latency, breaker state,
    fallbacks, audit and usage write failures, recent traces.
  - **Spend & Safety**: cost by tenant, team and model; tokens; budget warnings; policy blocks and
    flags by rule; tool calls by outcome; 4xx responses per tenant.

  Each scenario script ends by naming the panel that shows its effect, or saying that none does
  (the audit log and captured bodies are never dashboards).
- **Telemetry never fails a call.** Exporter errors stay in the exporter, the metrics listener
  runs on its own thread, and counting a call's usage is guarded (an odd usage value from an
  upstream is a warning, not a 500).

## Consequences

- One trace follows an agent's ticket through the gateway: the model call, its provider attempts
  and the MCP tool calls, when the agent sends one `traceparent` per ticket (the demo agent does).
- Latency as measured here includes the provider. The gateway's own overhead is measured with a
  load test in phase 9, not claimed here.
- Breaker state is per process (each replica reports what it last saw). With several replicas,
  the dashboard takes the max per target.
- Grafana in Compose allows anonymous, read-only viewing on `127.0.0.1` only. It is a local demo
  setting, not a deployment recommendation.
