# ADR 0005: Tenant policies in YAML files, and guardrails as configurable layers

- **Status:** Accepted
- **Date:** 2026-12-01

## Context

Different tenants want different rules: which models a team may use, how hard to check prompts
for injection, whether personal data may leave for a third-party provider, and how many requests a
key may make. These rules change more often than code and must be reviewable, but a bad edit must
never take the gateway down or quietly remove every rule.

Prompt-injection checks have a cost. The author's AI Lab experiment
[Poisoned Ticket](https://iambishal.com/ai-lab/projects/prompt-injection-defence-benchmark)
found no attack succeeded in 1,248 attacked episodes, including 384 with no defence, while the
defences themselves changed cost per episode and refusal behaviour. So the strength of the check is
a business choice for each tenant, not something to hard-code.

## Decision

- **One YAML file per tenant** (`<tenant-slug>.yaml`) in `DOORWAY_POLICY_DIR`, plus an optional
  `_default.yaml`; with neither, a built-in default (all models, guardrails `standard`, no
  redaction). Files can live in git and be reviewed like code; `doorway policy check` validates
  them in CI. A database-backed policy editor can come later behind the same schema.
- **Strict schema:** Pydantic models with unknown keys forbidden, parsed with `yaml.safe_load`
  only. A typo is an error, and so is an empty file (more often a half-written save than an intent
  to allow everything). Error messages name the place, never the value.
- **Hot reload, last good wins:** a file is re-checked at most every `DOORWAY_POLICY_RELOAD_SECONDS`
  (one `stat`; re-read only if it changed). A bad edit keeps the last good version and logs one
  ERROR per bad version; an unreadable file counts as a bad version. At startup every file is
  checked and remembered as the last good version, and the gateway refuses to start on an invalid
  file or a `DOORWAY_POLICY_DIR` that is not a directory.
- **Decisions are pure functions** (`policy/decide.py`) and every refusal names its rule:
  disallowed model → 403 `permission_error`; strict guardrail block → 400
  `Blocked by policy: rule <id> (guardrail level strict).`. Teams can narrow the tenant's model
  list, never widen it. Tool lists are deny-by-default (enforced from phase 5).
- **Injection heuristics are a layer, not a wall:** five named phrase rules run on normalised text
  (compatibility forms folded, accents, invisible and bidi characters removed, case-folded) of the
  **user** messages only. Each rule needs the object of the attack ("previous instructions",
  "system prompt"), not just a verb, so "ignore my previous email" or "turn off the safety lock"
  pass. Level `off` skips them, `standard` (the default) answers but flags the response
  (`X-Doorway-Guardrail`, `X-Doorway-Rules`), `strict` refuses. A corpus of ordinary support
  messages is part of the tests, so a rule that starts flagging real customers fails CI.
- **PII redaction** before the request leaves: cards (Luhn-checked), IBANs (mod-97), emails and
  international phone numbers become `[REDACTED:<kind>]`; the counts go in `X-Doorway-Redactions`.
- **Logs carry rule ids and counts only**, never prompt text or redacted values.
- **Per-tenant rate limits** in the policy override the gateway-wide settings from ADR 0004.

## Consequences

- Operators change policy with a file edit and no restart; a mistake degrades to "the previous
  rules", never to "no rules".
- Phrase rules catch common, lazy attacks and make them visible; they cannot catch every
  rewording, and the project never claims they do. Indirect injection arriving through tool
  results is not scanned here; phase 5 enforces tool access server-side, so a tool call outside
  the team's policy is refused whatever the model was persuaded to ask for.
- National-format phone numbers (no leading `+`) are not detected, by design: they look like order
  numbers. Redaction applies to requests, not to provider responses.
- The model-graded injection classifier described as optional in the design is deferred.
- Budgets and body-capture levels join the policy schema in phase 6; until then those keys are
  rejected as unknown, not silently ignored.
