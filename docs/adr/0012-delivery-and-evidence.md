# ADR 0012: Load test, live run, Helm, and where published numbers come from

- **Status:** Accepted
- **Date:** 2026-12-01

## Context

A gateway's claims are only as good as the numbers behind them, and numbers are easy to invent,
round up or measure badly (through 429s, on an unstated machine). Phase 9 adds the evidence a
reviewer expects: a load test, a run against a real model, a deployable Helm chart. It also adds
the rules that keep that evidence honest.

## Decision

- **No hand-written numbers.** Every published number is produced by a script from a real run of
  the repository it is published in. The reference implementation builds and smoke-tests the
  harnesses, and its own runs are never published.
- **Pinned, verified tools.** `make tools` downloads helm, kind, kubectl, k6, asciinema and agg at
  exact versions into a gitignored `.tools/` folder, checking each file's sha256 against the
  project's own checksum file (or, where it publishes none, GitHub's release digest). Nothing is
  installed system-wide.
- **The load test** (k6, `make loadtest`) runs against the mock provider, so it measures the
  gateway's own work, audit and metering included. `loadtest/report.py` writes results only
  for a run with no errors and complete metadata (hardware, OS, Docker, commit, date, k6
  version, concurrency, duration), and only into a marked block of `docs/benchmarks.md`.
- **The live run** (`make live-run`) is opt-in.
  - The key comes from the environment or a gitignored `.env`, and is never printed.
  - The `live` tenant has a hard monthly budget that the gateway enforces itself (USD 10 by
    default), and the script refuses to run without one.
  - The model is the cheapest flat-priced Claude model in the price table.
  - The result records the model, date, script and the task's cost.
- **The Helm chart** keeps Postgres and Redis external.
  - Secrets come only from existing Kubernetes Secrets.
  - Pods run as non-root on a read-only root filesystem.
  - A kind smoke test installs it for real, locally and in CI, using test-only Postgres and Redis
    manifests.

## Consequences

- `docs/benchmarks.md` stays "not run yet" until the maintainer runs the load test on the machine they
  want to state, and the numbers carry that machine with them.
- A live run costs real money, within the budget the gateway enforces.
- Production installs bring their own Postgres and Redis; the chart doesn't pretend to manage
  them.
