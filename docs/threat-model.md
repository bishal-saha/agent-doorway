# Threat model

What the gateway protects, where the trust boundaries are, and what stops each threat. Every
mitigation names the test that proves it; what is not mitigated is marked **residual**.

## Assets

| Asset | Why it matters | Where |
|---|---|---|
| Tenant and admin API keys | Spend and data access | Hashed in Postgres; raw only in the client's hands |
| Provider keys | Real money | Gateway environment only |
| Prompts and responses | Personal and business data | Never stored by default; hashes in the audit chain; redacted capture joins streamed text before redacting (`test_redacted_stream_catches_pii_split_across_deltas`) |
| The audit chain | Proof of what happened | Postgres, plus signed checkpoints outside it |
| Policies | What each tenant may do | YAML files in the policy directory |
| Budgets and usage | Spend control | Postgres, with a Redis counter |
| The checkpoint signing key | Detects a full rewrite of the chain | A file or secret the database never sees |

## Client ↔ gateway

| Threat | STRIDE | Mitigation | Test |
|---|---|---|---|
| A stolen or guessed key | Spoofing | 256-bit random keys, sha256-only storage, revocation | `test_hash_is_sha256_of_raw`, `test_revoked_key_rejected` |
| An unknown key probing | Spoofing | One message for missing, malformed, unknown and revoked keys | `test_unknown_key_rejected` |
| A client flooding the gateway | Denial of service | Per-key and per-tenant token buckets | `test_rate_limited_429_with_retry_after` |
| Prompt injection in user input | Tampering | Heuristic rules; strict tenants refuse | `test_strict_blocks_400_names_rule` |
| Injection inside tool results | Tampering | Flagged, never blocked (the agent must still read the result) | `test_tool_result_injection_flags_never_blocks` |
| Personal data sent to a provider | Information disclosure | Checksum-validated redaction before the call | `test_pii_redacted_before_provider` |
| A team overspending | Elevation of privilege | Monthly budgets, 402 at the limit, cut-short streams charged worst case | `test_team_hits_budget_warn_then_402_both_shapes`, `test_budgeted_stream_cut_short_charged_worst_case` |
| A model calling an undeclared or forbidden tool | Elevation of privilege | Output check before the client sees the call | `test_declared_tool_not_allowed_403` |
| A client-supplied tool schema freezing the gateway | Denial of service | Pattern time limits and refusals | `test_catastrophic_pattern_is_cut_off_and_blocks` |
| A client-supplied schema making the gateway fetch a URL | Information disclosure | Remote `$ref` never fetched | `test_remote_ref_in_schema_is_never_fetched_and_blocks` |
| Client values inflating metric series | Denial of service | Bounded labels; anything else is `other` | `test_unbounded_inputs_never_become_labels` |
| Body-parsing cost before authentication | Denial of service | residual: request bodies are read before auth (deferred, phase 8 review) | residual |

## Gateway ↔ MCP upstreams

| Threat | STRIDE | Mitigation | Test |
|---|---|---|---|
| A tenant policy pointing at the cloud metadata service | Information disclosure | Metadata addresses always refused, even if allowlisted | `test_metadata_denied_even_if_allowlisted` |
| DNS rebinding to an internal address | Information disclosure | Resolve, check every answer, dial the checked address | `test_metadata_answer_refused`, `test_dials_the_checked_ip_not_the_name` |
| One tenant's allowlist opening a host for another | Elevation of privilege | Allowlists per tenant, one client per tenant | `test_allowlist_for_one_tenant_does_not_open_it_for_another` |
| A hidden tool called by name | Elevation of privilege | Deny by default, checked before forwarding | `test_hidden_tool_called_by_name_refused_not_forwarded` |
| A retried write running twice | Tampering | Idempotency keys; timed-out writes marked "outcome unknown" | `test_timeout_marks_outcome_unknown_and_retry_is_refused` |

## Operators ↔ admin API and console

| Threat | STRIDE | Mitigation | Test |
|---|---|---|---|
| A tenant key on the admin API | Elevation of privilege | Separate admin key scope, same 401 | `test_tenant_key_refused_on_admin_api` |
| A revoked admin key's open console session | Spoofing | Every request re-checks the key | `test_revoked_key_ends_console_session` |
| A forged console cookie | Spoofing | HMAC-signed, compared in constant time; secret at least 32 bytes | `test_tampered_cookie_redirects`, `test_weak_console_secret_refused` |
| HTML in names reaching a page | Tampering | Autoescaped templates and a strict CSP | `test_console_escapes_names` |
| A cross-site login or logout | Tampering | `Origin` checked; SameSite=Strict cookie; console read-only | `test_cross_origin_login_refused` |
| A policy written outside the policy directory | Tampering | Only a valid slug names a file | `test_apply_refuses_bad_slug` |
| An admin change with no record | Repudiation | Audited in the same transaction, fail closed | `test_admin_change_rolled_back_when_audit_fails` |
| A copied console cookie after logout | Spoofing | residual: logout deletes the cookie; a copy lives up to 8 hours unless the key is revoked | residual |
| A policy applied whose commit then fails | Repudiation | residual: the file is live without its audit row (maintainer's call, phase 8) | residual |

## Gateway ↔ its own records

| Threat | STRIDE | Mitigation | Test |
|---|---|---|---|
| An edited audit row | Tampering | Hash chain; `doorway audit verify` names the row | `test_edited_row_is_hash_mismatch` |
| A deleted audit row | Repudiation | Sequence gaps detected; the table refuses UPDATE, DELETE, TRUNCATE | `test_deleted_row_is_seq_gap`, `test_update_and_delete_refused` |
| A full rewrite with recomputed hashes | Tampering | Signed checkpoints outside the database | `test_rewrite_detected_by_checkpoint` |
| Concurrent writes forking the chain | Tampering | The tenant's head row is locked for each append | `test_concurrent_appends_stay_linear` |
| A call made while the audit log is down | Repudiation | The start row is written first; no row, no call | `test_start_write_fails_503_no_dispatch` |
| Prompt text leaking into traces or metrics | Information disclosure | Names and counts only; exceptions never recorded on spans | `test_no_text_in_spans_or_metrics`, `test_no_exception_text_on_spans` |
| Rows written after the latest checkpoint rewritten | Tampering | residual: the window between checkpoints (300 s by default) | residual |
| A database superuser editing rows | Tampering | Detected, not prevented (scenario 6) | `test_edited_row_is_hash_mismatch` |

## Residual risks

Beyond the rows above, the review minors deferred in each phase are listed in the reference's
`devlogs/progress.md` backlog. The ones with a security angle:
- Grafana's default admin login still works on `127.0.0.1` in the Compose demo.
- A client can mark its trace "not sampled", or attach its spans to a known trace id.
- Admin keys have no roles: each one grants everything.
- A reverse proxy that rewrites `Host` breaks the console's `Origin` check.
