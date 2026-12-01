# ADR 0011: HTMX console + API-first admin

- **Status:** Accepted
- **Date:** 2026-12-01

## Context

Until phase 8 every admin action (tenants, keys, policies, usage, audit, purges) went through the
CLI, which needs shell access to a gateway container. Operators also need a page to look at, and
other tools need an API. The design rules out a full admin SPA, and the project ships one Python
deployable.

## Decision

- **One service layer, three clients.**
  - Every admin capability is a function taking a database session and plain arguments
    (`admin/service.py`, `admin/admin_keys.py`, `admin/policies.py`, `admin/views.py`,
    `metering/report.py`, `audit/queries.py`, `audit/verify.py`, `audit/bodies.py`).
  - The JSON admin API (`/admin/api/v1`), the console (`/console`) and the CLI call those
    functions. None of them touches the database except through them.
  - Audit verification moved out of the CLI into `audit/verify.py`, so all three give the same
    answer.
- **API-first.** The admin API is documented in the OpenAPI spec: every route has a response
  model, the tag `admin`, and the `AdminKey` bearer scheme, and a test walks the router to keep it
  that way. A React or Angular console can be generated against it later without gateway changes.
- **Admin keys are a separate scope.**
  - They look like `dwa_<8 hex>_<secret>` and are stored as sha256 hashes, like tenant keys.
  - Only the CLI can create, list or revoke them. It has database access, so it bootstraps the
    first one; the API can't mint admin keys.
  - A missing, malformed, unknown, revoked or tenant key on the admin API gets the same 401.
- **Admin changes are audited, fail closed.** Creating or revoking a tenant key, applying a
  policy, and purging bodies append `admin.key_created`, `admin.key_revoked` or `admin.policy_applied` to the
  tenant's chain in the same transaction, with the admin key's prefix. If that row can't be
  written, the change rolls back and the client gets a 503, the same rule as for calls (ADR 0009).
- **Policy apply.** It validates first (a bad policy changes nothing), records the policy's
  sha256, then replaces `<policy dir>/<tenant>.yaml` atomically (temporary file and
  `os.replace`); the hot reload picks it up.
  - Only a valid slug names a file.
  - With no policy directory the API answers 409.
  - The file is written inside the transaction. A failed write rolls the audit row back; a commit
    failing after the write is the remaining window.
  - It assumes one gateway replica, or a policy directory shared by all replicas. In Compose the
    policy directory is a named volume (it starts as a copy of the image's demo policies), so an
    applied policy survives the container being re-created; `docker compose down -v` resets it.
  - The temporary file is `.apply-*.tmp`, never `*.yaml`, so one a crash leaves behind is not
    loaded as a policy at startup. A file that can't be read or written is a 503, not a 500.
- **The console is server-rendered and read-only.**
  - FastAPI with Jinja2 (autoescape on) and htmx: live usage polls a fragment every 10 s, and
    "Verify the chain" loads a fragment. Pages: tenants, a tenant's teams and keys, usage,
    budgets, recent blocks, audit log.
  - Only login and logout are POSTs (both check `Origin`); every change goes through the API or
    the CLI. That keeps cross-site request forgery off the table.
  - Captured bodies are never shown: `doorway bodies show` stays the only view.
- **Console sessions.**
  - Logging in with an admin key sets `doorway_console` = `<admin key id>.<expiry>.<HMAC-SHA256>`:
    `HttpOnly`, `SameSite=Strict`, `Path=/console`, plus `Secure` when
    `DOORWAY_CONSOLE_SECURE_COOKIE` is set.
  - Sessions last 8 hours. Every request re-checks the key, so revoking it ends its sessions.
  - The signing secret is `DOORWAY_CONSOLE_SECRET`, or a random one per process (sessions end on
    restart).
  - Every console response carries `Content-Security-Policy: default-src 'self';
    frame-ancestors 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin` and
    `Cache-Control: no-store` (Back after logout shows nothing).
  - `DOORWAY_CONSOLE_SECRET` must be at least 32 bytes; empty means unset.
  - Logout deletes the cookie; a copied cookie stays valid until it expires (8 hours) unless the
    admin key is revoked.
- **Vendored, pinned assets.** htmx 2.0.11 (0BSD) and Pico CSS 2.1.1 (MIT, the classless build)
  are copied from their npm packages into `console/static` with their licence files. No CDN, no
  build step, and no Gentryx kit in the public repo.

## Consequences

- A screenshot-ready console comes with `docker compose up`, and the CLI, the API and the console
  can't drift apart, because they share one implementation.
- The console can't change anything yet. Revoking a key or purging bodies from a page would need
  CSRF tokens; that is backlog, not this phase.
- Policy apply over HTTP writes to the gateway's filesystem. With several replicas, use a shared
  volume or apply the files through deployment instead.
- Admin keys grant everything (there are no admin roles). A narrower scope is backlog.
