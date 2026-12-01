# Benchmarks

## What is measured

The gateway's latency under load, with the **mock provider**, which answers in-process and does
no network I/O. So the numbers below are the gateway's own work for each call:
- API key authentication and rate limiting;
- the tenant's policy (models, guardrails, PII redaction) and the team's budget check;
- the audit log's start and end rows (written before and after every call, ADR 0009);
- usage metering;
- the mock's answer.

They are not the latency of a real model, which adds the provider's own time on top.

Three scenarios run one after the other, each at a constant number of virtual users for a fixed
time (`loadtest/gateway.js`):

| Scenario | Request |
|---|---|
| `json` | `POST /v1/chat/completions`, a short prompt, JSON answer |
| `stream` | the same, `stream: true` (latency to the end of the stream) |
| `mcp` | `POST /v1/mcp/orders`, `tools/list` through the MCP proxy |

The load test's tenant (`policies/loadtest.yaml`) has rate limits off, so the run measures
latency, not refusals.

## How to run it

```bash
make tools                          # pinned k6 (and the other tools) in .tools/bin
docker compose up -d --build --wait
make loadtest                       # VUS=10 DURATION_S=30 by default
make loadtest PUBLISH=1             # also writes the results below
```

`loadtest/report.py` refuses to produce a report when any scenario had errors, or when the
run's metadata (CPU, cores, memory, OS, Docker, commit, date, k6 version, virtual users,
duration) is incomplete. Every number below is written by that script from a real run of this
repository; none is typed by hand.

## Results

<!-- results:start -->
Not run yet. Run `make loadtest PUBLISH=1` on the machine you want to measure.
<!-- results:end -->
