# Policies

Each tenant has one policy file, `<tenant-slug>.yaml`, in `DOORWAY_POLICY_DIR`. A tenant without a
file gets `_default.yaml` (or, without that, the built-in default). Files are validated before
use: an unknown key, a wrong type or an empty file is an error that names the place, never the
value. A changed file is picked up within `DOORWAY_POLICY_RELOAD_SECONDS`; a broken edit keeps
the last good policy (ADR 0005). Check a file with `doorway policy check FILE`; apply one with
`doorway policy apply TENANT FILE` or `PUT /admin/api/v1/tenants/{tenant}/policy` (ADR 0011).

## Top level

| Field | Type | Default | Meaning |
|---|---|---|---|
| `version` | `1` | `1` | Schema version. |
| `models` | list of names or globs | `["*"]` | Models the tenant may use (`claude-*`, `mock`); an alias is matched by its name. |
| `guardrails` | object | see below | Prompt-injection checks. |
| `pii` | object | see below | Personal-data redaction before the provider sees the prompt. |
| `rate_limits` | object | see below | Requests per minute for this tenant's keys. |
| `teams` | map of team slug → object | `{}` | Per-team models, tools and budget. |
| `mcp_servers` | map of name → object | `{}` | Upstream MCP servers, reached at `/v1/mcp/<name>`. |
| `bodies` | object | see below | Whether prompt and response text is kept (ADR 0009). |

## `guardrails`

| Field | Type | Default | Meaning |
|---|---|---|---|
| `level` | `off`, `standard`, `strict` | `standard` | `standard` flags (headers, logs, audit); `strict` refuses with a 400; `off` skips the checks. A bare YAML `off` means the level. |
| `disabled_rules` | list of rule ids | `[]` | Rules to skip for this tenant. |

## `pii`

| Field | Type | Default | Meaning |
|---|---|---|---|
| `redact` | boolean | `false` | Replace detected items with `[REDACTED:<kind>]` before the call. |
| `kinds` | list of `card`, `iban`, `email`, `phone` | all four | What to detect (cards and IBANs are checksum-validated). |

## `rate_limits`

| Field | Type | Default | Meaning |
|---|---|---|---|
| `key_per_minute` | integer ≥ 0 or unset | unset | Per API key; unset uses `DOORWAY_RATE_LIMIT_KEY_PER_MINUTE`; `0` turns it off. |
| `tenant_per_minute` | integer ≥ 0 or unset | unset | For all the tenant's keys together; unset uses the gateway setting; `0` turns it off. |

## `teams.<team>`

| Field | Type | Default | Meaning |
|---|---|---|---|
| `models` | list or unset | unset | Narrows the tenant's models for this team; unset inherits them. |
| `tools` | list of `server.tool` (globs allowed) or unset | unset | MCP and function tools the team may use; unset means none (deny by default). |
| `budget` | object or unset | unset | A monthly spending limit (below). |

### `teams.<team>.budget`

| Field | Type | Default | Meaning |
|---|---|---|---|
| `monthly_usd` | decimal ≥ 0.000001 | required | The calendar-month (UTC) limit; calls are refused with a 402 once spent (ADR 0008). |
| `warn_at` | decimal in (0, 1] | `0.8` | Share of the budget from which responses carry `X-Doorway-Budget: warning`. |

## `mcp_servers.<name>`

| Field | Type | Default | Meaning |
|---|---|---|---|
| `url` | `http://` or `https://` URL | required | The upstream MCP endpoint; no credentials or fragment; checked against the egress policy when connecting (ADR 0007). |
| `timeout_seconds` | number in (0, 60] | `10` | The whole exchange with the upstream for one call. |

## `bodies`

| Field | Type | Default | Meaning |
|---|---|---|---|
| `capture` | `off`, `redacted`, `full` | `off` | `off`: hashes only. `redacted`: text kept after PII redaction. `full`: text kept as sent (dev, test and short investigations). |
| `retention_days` | integer 1–3650 | `30` | Captured text is deleted after this many days; `doorway bodies purge` deletes it sooner. |

## Example

```yaml
version: 1
models: ["mock", "claude-*"]
guardrails:
  level: strict
pii:
  redact: true
teams:
  support:
    models: ["mock"]
    tools: ["orders.lookup", "orders.status"]
    budget:
      monthly_usd: 25
      warn_at: 0.5
mcp_servers:
  orders:
    url: http://kestrel-mcp:8000/orders/mcp
    timeout_seconds: 5
bodies:
  capture: redacted
  retention_days: 14
```
