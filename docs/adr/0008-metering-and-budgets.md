# ADR 0008: Usage records, a cited price table, and monthly team budgets

- **Status:** Accepted
- **Date:** 2026-12-01

## Context

The gateway governs which models, prompts and tools a team may use, but not what any of it costs.
Teams running agents need two things a provider bill can't give them: the cost of one task (all
the calls an agent made to answer one ticket), and a limit that stops a runaway agent before the
month's bill arrives.

## Decision

- **Money is exact.** Prices are `Decimal` USD per million tokens. A call's cost is an integer
  number of micro-dollars (USD / 1,000,000): with prices per million tokens that is simply
  `input_tokens x input_price + output_tokens x output_price`, rounded **up**, so no call is
  free by rounding. Nothing in `metering/` uses a float; YAML numbers are read through `str`.
  Clients and the CLI see USD with 6 decimals.
- **A versioned price table with citations.** `metering/prices.yaml` ships with the gateway and
  can be replaced with `DOORWAY_PRICES_FILE`. Every real entry names an `https` source and the
  date it was read; the loader refuses one that doesn't. Mock entries are labelled "demo price,
  not a real price". The Claude prices were read from Anthropic's pricing page on 2026-12-01.
  Each usage record stores the table's `version`, so old costs can be explained after a price
  change.
- **What the table does not model.** Only base input and output prices. The gateway sends no
  prompt-cache, batch, fast-mode or data-residency options, so their multipliers don't apply. A
  model whose price depends on prompt length (Claude Haiku 5.5) is left out rather than priced
  wrongly: a team with a budget can't use it until it is priced.
- **Priced by the model that answered.** A fallback chain can answer `smart` with a cheaper or
  dearer model, so the record stores both names and prices the routed one.
- **One record per call.** A JSON call is recorded when the model has answered, before the output
  checks: a call the gateway then blocks was still made and billed. A stream is recorded once,
  when it ends however it ends: `complete` with its usage if it reached its last event, otherwise
  `incomplete` (client gone, provider failed, output blocked); for a team with a budget it is
  charged the worst case (see Consequences). The write is shielded from cancellation and bounded to
  2 seconds. `X-Task-Id` (1-128 characters of `[A-Za-z0-9._:-]`) groups calls into a task;
  JSON responses carry `X-Doorway-Cost`.
- **Recording fails open.** A failed write is a warning (at most once a minute), never a failed
  request: the client already has its answer (the ADR 0004 stance, applied to bookkeeping).
- **Budgets per team and calendar month (UTC)**, in the tenant policy:
  `budget: {monthly_usd, warn_at}` (`warn_at` defaults to 0.8). At `warn_at` of the budget,
  responses carry `X-Doorway-Budget: warning; used=<pct>%`; at the budget, calls get a **402**
  `budget_exceeded_error` (rule `budget.exceeded`) and are not sent. A team with a budget is
  refused a model (or an alias with any target) that has no price (`budget.unpriced`): an
  unpriced model could spend without limit. Teams without a budget are unaffected; their unpriced
  calls are recorded with no cost.
- **Spend: a counter over the source of truth.** Postgres `usage_records` is the truth. A Redis
  counter per team and month makes the check one read. A missing counter is seeded from the
  Postgres sum (never started from zero, which would allow a second budget), and the counter is
  only incremented once it exists. The counter can drift from Postgres (an increment lost to a
  Redis error or a cancelled request, or a seed racing a concurrent increment), so it lives only
  60 seconds before it is re-seeded, and a failed increment drops it at once: a drift lasts at
  most a minute, not the month. If Redis fails, spend is read from Postgres: slower checks, not
  more permissive ones.

## Consequences

- Cost per task and spend by team or model are one command (`doorway usage task|report`), from
  records that say which price version they used.
- **Overshoot is bounded, not zero.** The check uses spend recorded before the call starts, so
  calls already in flight when the budget is reached all complete: a team can go over by the cost
  of its concurrent calls. Reserving an estimated cost before each call would close that gap at
  the price of guessing output length; that is deferred.
- **A stream cut short is charged the worst case, for teams with a budget** (maintainer decision,
  2026-12-01). Providers report output tokens only at the end, so a client could otherwise spend
  past a budget by abandoning streams. Such a stream is charged its input tokens plus the
  `max_tokens` the gateway sent (the OpenAI shape sends 1024 when the client sets none): an upper
  bound, never an estimate, so a budget can stop a team slightly early but not late. The input
  count comes from a `StreamStart` event, which the Anthropic adapter (from `message_start`) and
  the mock send just before the first content, so retries and fallback still end where they did.
  OpenAI-compatible providers report input only at the end, so for them only the output part of
  the worst case is charged. The record keeps the real token counts it knows (input, no output)
  and the worst-case cost. Teams without a budget are unchanged: no cost for an incomplete stream.
- Prices are a snapshot; whoever runs the gateway keeps the table current. A wrong or missing
  price is visible: every real entry says where it came from and when.
