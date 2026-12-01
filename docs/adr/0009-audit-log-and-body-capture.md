# ADR 0009: A hash-chained audit log, signed checkpoints, and opt-in body capture

- **Status:** Accepted
- **Date:** 2026-12-01

## Context

A control plane for AI traffic has to answer "what happened?" months later, and be believed: which
team called which model or tool, what the gateway decided and why, what it cost. Logs can be edited.
The prompts themselves are often personal data that should not be kept by default, and must be
erasable when they are kept. Tamper evidence and erasure pull in opposite directions; this ADR is
how the gateway gets both.

## Decision

- **One hash chain per tenant** (`audit_events`). Each row holds the previous row's hash and its
  own: `sha256(prev_hash + "\n" + canonical JSON of the row)`. The canonical JSON is fixed to the
  byte (sorted keys, no spaces, UTC times with microseconds, lower-case UUIDs, no floats), so anyone
  can recompute it. Per tenant, not global: each tenant's chain can be verified (and handed over)
  alone, and tenants don't queue behind each other. Appends lock the tenant's head row
  (`audit_heads`, `SELECT ... FOR UPDATE`), so concurrent requests on any number of gateway
  processes still form one line with no gaps.
- **Append-only in the database.** A trigger refuses `UPDATE`, `DELETE` and `TRUNCATE` on
  `audit_events`. Team and key are plain values, not foreign keys, so nothing cascades into the log.
- **What a row holds.** Tenant, team, key prefix, task id, the model asked for and the one that
  answered (attempts, fallback), tokens, cost, latency, HTTP status, the decision (`allow`, `flag`,
  `block`) and its rule ids, the MCP tool and server, and the **sha256 of the prompt and of the
  response, never their text**. The prompt hash covers the raw request body as received; the
  response hash covers the exact bytes sent (the JSON body, or every byte of a stream). A client
  that kept a disputed exchange proves it by hashing what it sent and received.
- **Events.** A model call writes `call.start` and `call.end` (sharing a `call_id`); an MCP tool
  call writes `tool.start` and `tool.end`; a request refused before any call (policy, budget,
  guardrail) writes `request.refused`; a tool the team may not use writes `tool.refused`; every
  body purge writes `bodies.purged` with its filter and count. 401s (no tenant yet), 429s (volume;
  counted by metrics in phase 7) and health probes are not audited.
- **Fail closed (owner decision, 2026-12-01).** The start row is written **before** the model or
  tool is called. If it can't be written within 2 s, the request gets a 503 ("The audit log can't
  be written right now, so the call was not made. Try again later.") and nothing is called: no
  call the gateway could have stopped goes unrecorded. An end row that fails after the provider has
  answered does not withhold the answer (it was made and billed); the start row with no end is
  what `doorway audit verify` reports as an unfinished call. A refusal whose row fails is still
  refused. This is the opposite of metering (ADR 0008), which never fails a call.
- **Signed checkpoints.** A chain proves rows weren't edited one at a time, but someone who can
  write the whole table can recompute every hash. So the gateway signs each tenant's head with an
  **Ed25519** key that never enters Postgres, and appends the signed line to
  `<DOORWAY_CHECKPOINT_DIR>/<tenant id>.jsonl` (every `DOORWAY_CHECKPOINT_INTERVAL_SECONDS`, 300 by
  default, when the head moved; or on demand with `doorway audit checkpoint`). `doorway audit verify`
  checks each line's signature and that the chain still has the signed hash at that `seq`.
- **The window.** Rows written after the latest checkpoint are protected only by the chain until
  the next checkpoint. A shorter interval narrows the window.
- **The key.** The gateway holds the private key to sign. In the Compose demo it is generated into
  a named volume by the `migrate` service; in production it belongs in a secret manager or KMS, and
  the checkpoint files in storage the database administrators can't write (object storage with a
  retention lock, for example). `verify` needs only the public key.
- **Body capture is opt-in, per tenant** (`bodies: {capture, retention_days}` in the policy):
  `off` (the default: hashes only), `redacted` (every JSON string run through the PII redactor,
  all four kinds; in a stream the answer text of all events is joined and redacted as one, since
  models split an email or card number across events) or `full` (the exact bytes that were
  hashed). Captured
  text lives in a separate table, `captured_bodies`, with an expiry (`retention_days`, 30 by
  default), deleted by a gateway loop, and erasable on request with `doorway bodies purge`. A
  purge deletes text and appends its audit row in one transaction. Capture is fail open: a body
  that can't be saved is a warning, never a failed call.
- **Erasure never breaks verification.** The chain holds only hashes of the bodies, so deleting
  them leaves every row and every checkpoint valid.

## Consequences

- `doorway audit verify --tenant T` exits 1 on `hash_mismatch` (a row edited), `link_broken`,
  `seq_gap` (a row deleted), `truncated`, `checkpoint_mismatch` (a full rewrite) or `bad_signature`
  (a checkpoint line edited, copied from another tenant or signed by another key). Unfinished calls
  are a warning unless `--strict`. Without a key and checkpoints it says plainly that a full
  rewrite can't be detected.
- Every model call costs two extra short transactions on the tenant's head row. Calls of one
  tenant queue on that lock for the length of an insert. Other tenants don't wait on that lock,
  but waiting appends hold connections from the shared pool, so sustained traffic from one hot
  tenant can slow everyone's start rows (not load-tested yet; phase 9 measures it).
- When Postgres is down the gateway refuses calls with a 503 instead of making unaudited ones.
  (It already needed Postgres to check API keys.)
- A database superuser can still change rows (scenario 6 does, with triggers off). The point is
  that it is detected, not that it is impossible.
- Values a client controls (a model or tool name, a task id) are cut to their column's size,
  and NUL replaced, before a row is hashed: a value the database would refuse must not look
  like an audit outage.
- Hashes of short, guessable prompts can be brute-forced. The chain never claims they are secret,
  only that they bind the row to the exchange.
- `full` capture keeps personal data as sent. It is meant for dev and test tenants and short
  investigations; the default is `off`.
