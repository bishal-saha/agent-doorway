# ADR 0006: Tool calling through the gateway, with every call checked

- **Status:** Accepted
- **Date:** 2026-12-01

## Context

Agents use tools: the client declares tools, the model asks for one to be called, the client runs
it and sends the result back. Until phase 5 the gateway refused any request with tools, so no real
agent could use it. Passing tools through is not enough for a control plane: a model can ask for a
tool that was never offered, call one with arguments that don't fit its schema, or call one the
team is not allowed to use. And tool results are text written by someone other than the caller (a
ticket, an email, a web page), which is how indirect prompt injection arrives.

## Decision

- **Tools in the canonical model (ADR 0003):** `ToolDef`, `ToolChoice`, `ToolCall`, `ToolResult`;
  `Message` keeps plain-text `content` and adds `tool_calls` (assistant) and `tool_results` (user).
  Both API shapes and both provider adapters translate to and from these, including streams.
  OpenAI `tool` messages become one user turn of results; Anthropic `tool_use` / `tool_result`
  blocks map one to one.
- **Whole calls only.** Adapters buffer the upstream fragments (Anthropic `input_json_delta`,
  OpenAI `delta.tool_calls` by index) and the canonical stream carries one complete
  `ToolCallEvent` per call. Both wire formats allow a call's arguments in one piece, and only a
  whole call can be checked. A stream cut inside a call is a retryable error; malformed tool JSON
  from the upstream is not retryable. Text still streams as it arrives.
- **Output checks before the client sees a call:** the tool must have been declared
  (`output.tool_not_declared`), its arguments must validate against the declared JSON Schema
  (`output.tool_arguments`, Draft 2020-12), and the team must be allowed it (`teams.<team>.tools`).
  A failure is the model's, so it is a **502** `Blocked by policy: rule <id>.` with
  `X-Doorway-Rules`; in a stream, the format's error event and no normal terminator. The detail
  (tool, JSON path, schema keyword, never a value) goes to the log.
- **Client schemas can't hurt the gateway.** Tool schemas come from clients, so:
  - *no fetching:* the JSON Schema library would fetch a remote `$ref` by default (server-side
    request forgery). Only local references (`#/...`) are accepted (400 otherwise), and validation
    uses a registry that never retrieves anything;
  - *no frozen event loop:* `pattern`, `patternProperties` and `additionalProperties` match with
    the `regex` library under a 0.2 s budget per call (Python's `re` would run `^(a|aa)+$` on 60
    characters for hours); `unevaluatedProperties` next to `patternProperties` is refused at
    ingestion because the library matches that pair with `re`;
  - *no crash:* schemas and tool-call arguments nested deeper than 64 levels are a 400;
    self-referencing schemas and recursion are caught.

  A call whose schema can't be applied safely is blocked (`output.tool_schema`): fail closed.
- **Which tools a team may offer.** Policy names use dots; the first `__` in a function name stands
  for one (`orders__lookup` → `orders.lookup`). If a team has a `tools` list, every declared tool
  must match it (403 before any provider call) and every call is checked against it; without a
  list, function tools are unrestricted, because the client, not the gateway, runs them. MCP tools
  (phase 5b) are run by the gateway and are deny-by-default.
- **Tool results are untrusted:** scanned with the ADR 0005 injection rules, but a hit only ever
  flags (`X-Doorway-Tool-Result-Rules`), even at the strict level. PII redaction covers tool
  results and the string values in tool-call arguments.

## Consequences

- Any OpenAI- or Anthropic-SDK agent can run through the gateway with tools, on the mock provider
  with no key (`demo/tool-call.sh`), and a model's bad call never reaches it.
- Buffering delays a tool call until its last fragment; text is not delayed.
- The author's experiment [Poisoned Ticket](https://iambishal.com/ai-lab/projects/prompt-injection-defence-benchmark)
  found no attack succeeded in 1,248 attacked episodes, while defences changed cost and refusal
  behaviour; flag-only scanning of tool results keeps the agent loop working and makes attempts
  visible. Blocking is left to the tools themselves and, for MCP tools, to the gateway's
  allowlist in phase 5b.
- **Known limit of flag-only results:** under `strict`, an application that controls the request
  shape could wrap its own text in an invented tool call and result to get "flag" instead of
  "block". The gateway can't tell a genuine earlier result from an invented one without storing
  conversations. In practice the caller is the tenant's own application (end users don't shape
  the message list), so this is documented rather than blocked.
- OpenAI `tool` messages have no error flag, so an Anthropic-style `is_error` result reaches an
  OpenAI-compatible upstream as plain content.
- Still refused with a clear 400: images, `parallel_tool_calls: false`,
  `disable_parallel_tool_use: true`, OpenAI's legacy `functions`, Anthropic server tools.
- Phase 5b adds the MCP tool proxy, the egress (SSRF) policy for upstream MCP servers, per-tool
  timeouts, idempotency keys and scenario 3.
