# ADR 0007: An MCP proxy at /v1/mcp/{server}, with egress rules for tenant-configured upstreams

- **Status:** Accepted
- **Date:** 2026-12-01

## Context

ADR 0006 checks the tool calls a model makes, but the client still runs the tools wherever it
likes. To govern tools, agents have to reach them through the gateway. Tenants bring their own
MCP servers, so the gateway must also connect to URLs that tenants choose: without a rule, a tenant
could point one at the cloud metadata service or an internal admin API (server-side request
forgery).

## Decision

- **A real MCP endpoint.** `/v1/mcp/{server}` is an MCP server over streamable HTTP (one low-level
  `mcp` 2.3.0 `Server`, stateless, plain-JSON responses). Any MCP client works unchanged. Behind it
  the gateway is an MCP client to the tenant's upstream server.
- **Upstream servers are registered in the tenant policy** (`mcp_servers: <name>: {url,
  timeout_seconds}`), reviewed and hot-reloaded like the rest of the policy (ADR 0005). Loading
  refuses non-http(s) URLs, credentials or fragments in a URL, and literal cloud-metadata
  addresses. Every other address is judged when connecting, because the operator's allowlist
  lives in settings.
- **The door:** a Bearer key (401), the key's and tenant's rate limits (429), and the server name
  looked up in the caller's own policy (404, so tenants can't probe each other's names). The
  caller is handed to the MCP handlers in a contextvar, which the SDK copies per request.
- **Tools:** `tools/list` shows only the team's allowed tools (`server.tool` names, deny by
  default). `tools/call` is decided before anything is forwarded: allowed → exists upstream →
  arguments valid (the ADR 0006 time-boxed schema check, fail closed) → forwarded. Refusals are
  MCP tool errors (`is_error`), so the agent's model can read them; logs carry names and rule ids,
  never arguments or results. Upstream transport failures are reported in the gateway's own
  words. The whole upstream exchange (connect, list, call) runs within the server's timeout.
- **Idempotency for writes:** a call to a tool not marked read-only that carries
  `_meta["idempotency-key"]` runs once per tenant, team, server, tool, key and arguments. The
  result is stored for 24 h (Redis, shared by replicas). A concurrent duplicate gets a tool error.
  If the tool answered with an error, or egress refused the call so it never left, the key is
  forgotten and a retry really runs. If the call timed out or failed after it was sent, the write
  may have happened: the key is marked "outcome unknown" for 24 h and a retry is refused with an
  explanation, never run a second time. The key is forwarded upstream. Keys only come from the client:
  guessing them from arguments would merge two real, identical refunds. If the store is down, calls
  run without deduplication (fail open, as in ADR 0004).
- **Egress rules, applied where the socket is opened.** A guarded `httpcore2` network backend
  resolves the host, refuses the connection if *any* answer is forbidden, and dials the address it
  checked, so a second lookup can't return something else (DNS rebinding). TLS still verifies
  against the host name. Redirects are not followed; proxy environment variables are off.
  Allowed: IPv4 that is globally routable (not multicast, not CGNAT `100.64.0.0/10`, which Python
  doesn't call private), and IPv6 only in global unicast `2000::/3` minus the tunnelling and
  documentation prefixes (6to4, Teredo, NAT64, `2001:db8::/32`). That shuts out forms Python calls
  "global" though they reach internal space (NAT64, the deprecated site-local `fec0::/10`). IPv4
  carried inside IPv6 (mapped, compatible, SIIT, 6to4, Teredo, NAT64) is unwrapped, and the cloud
  metadata addresses (`169.254.169.254`, `fd00:ec2::254`) are never allowed in any form.
- **Narrow exceptions, per tenant:** `DOORWAY_EGRESS_ALLOWED_HOSTS` and
  `DOORWAY_EGRESS_ALLOWED_CIDRS` are JSON maps from tenant slug (or `"*"`) to host names,
  `host:port` entries or CIDRs (at most /24 or /64, enforced at startup). Tenants write their own
  server URLs, so one tenant's exception must not open a host to every tenant: otherwise tenant B
  could register tenant A's internal server under its own tool policy. The demo stack lets only
  the two Kestrel tenants reach `kestrel-mcp:8000`.
- **One guarded client per tenant:** a pooled connection is reused without a new connect, so a
  pool shared by tenants would skip the next tenant's egress check. Each tenant's pool also has
  its own limit (20 connections) and a 5-second wait for a free connection, so one tenant's
  hanging server can't hold every tenant's MCP traffic.
- **The SDK's DNS-rebinding Host check is off** for this endpoint. It protects unauthenticated
  local servers from web pages. This endpoint refuses requests without a Bearer key, which a page
  can't send to another site without CORS.

## Consequences

- An agent sees and can call only what its team may use. A hidden tool called by name never
  reaches the upstream, a slow server can't hold a request past its timeout, and a retried write
  doesn't run twice.
- A tenant-configured URL can't reach the gateway's own network, the metadata service or other
  internal services unless the operator names them.
- Each proxied request opens a fresh upstream session (stateless, simple, a few extra round trips).
  Keeping sessions or caching `tools/list` across requests is deferred, as are a circuit breaker
  per MCP server, resources and prompts passthrough, and OAuth to upstreams.
- Provider base URLs (Anthropic, OpenAI-compatible) are set by the operator, not tenants, so they
  don't go through the egress rules (design §8).
