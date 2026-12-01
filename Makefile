.PHONY: tools loadtest live-run kind-smoke gif check fmt test test-integration demo-2 demo-3 demo-4 demo-5 demo-6 demo-7 demo-admin demo-agent demo-test

## Run every quality gate: lint, format check, types, unit tests.
check:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run pytest

## Auto-fix lint issues and format the code.
fmt:
	uv run ruff check --fix .
	uv run ruff format .

## Unit tests only (fast, no Docker).
test:
	uv run pytest

## Integration tests (need Docker for Postgres/Redis containers).
test-integration:
	uv run pytest -m integration

## Tests that need the pinned tools (helm): run `make tools` first.
test-tools:
	uv run pytest -m tools

## Scenario 2: one injection attempt, a standard and a strict tenant (needs `docker compose up`).
demo-2:
	./demo/scenario-2-injection.sh

## Tests of the demo upstream MCP servers (their own uv project in demo/kestrel-mcp).
demo-test:
	cd demo/kestrel-mcp && uv run pytest -q

## Scenario 3: MCP tools only through the gateway, filtered per team (needs `docker compose up`).
demo-3:
	./demo/scenario-3-tools.sh

## A small Kestrel agent: chat model (mock) + MCP tools, all through the gateway.
demo-admin:
	./demo/admin-tour.sh

demo-agent:
	./demo/kestrel-agent.sh

## Scenario 5: a team reaches its monthly budget (warning header, then 402) and the cost per task.
demo-4:
	./demo/scenario-4-outage.sh

demo-5:
	./demo/scenario-5-budget.sh

demo-6:
	./demo/scenario-6-tamper.sh

demo-7:
	./demo/scenario-7-bodies.sh

## Pinned, checksum-verified dev tools (helm, kind, kubectl, k6, asciinema, agg) in .tools/bin.
tools:
	./tools/fetch-tools

## Load test against the mock provider (needs `make tools` and the Compose stack). PUBLISH=1 writes
## the results into docs/benchmarks.md.
loadtest:
	VUS=$(or $(VUS),10) DURATION_S=$(or $(DURATION_S),30) PUBLISH=$(PUBLISH) ./loadtest/run.sh

## Opt-in live run against the Claude API (your key in .env; USD 10 hard budget, policies/live.yaml).
live-run:
	./demo/live-run.sh

## Install the Helm chart into a throwaway kind cluster and check it (needs `make tools`).
kind-smoke:
	./deploy/kind/smoke.sh

## Record the demo GIF (needs `make tools` and the stack up). PUBLISH=1 writes docs/demo.gif.
gif:
	PUBLISH=$(PUBLISH) OUT=$(OUT) ./demo/record-gif.sh

