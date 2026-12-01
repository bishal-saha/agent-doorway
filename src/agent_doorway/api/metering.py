"""Metering in the request path: task ids, usage events, and recording streams exactly once.

A JSON response is recorded as soon as the model has answered, before the output checks, so a call
the gateway then blocks (a 502) is still recorded: the provider charged for it either way.

A stream is recorded when it ends, however it ends. ``record_stream`` wraps the event stream; its
``finally`` runs once whether the stream reached its last event, the provider failed half-way, an
output check stopped it, or the client went away (the server then closes the generator). Only a
stream that reached ``StreamEnd`` is "complete" with its token counts; anything else is
"incomplete" with what is known (nothing, today). The write is shielded from cancellation, so a
disconnect can't skip it, and bounded to 2 seconds, so a slow database can't hold the request.
"""

import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime

import anyio
from fastapi import Request

from agent_doorway.api.audit import note_usage
from agent_doorway.api.errors import GatewayError
from agent_doorway.auth.principal import Principal
from agent_doorway.metering.budget import budget_check
from agent_doorway.metering.prices import PriceTable, cost_micros, usd
from agent_doorway.metering.spend import SpendTracker, month_key
from agent_doorway.metering.usage import UsageEvent, UsageRecorder, UsageStatus
from agent_doorway.policy.model import Budget
from agent_doorway.policy.store import PolicyStore
from agent_doorway.providers.base import StreamEnd, StreamEvent, StreamStart, Usage
from agent_doorway.providers.router import ProviderRouter
from agent_doorway.reliability.dispatch import Served
from agent_doorway.telemetry.metrics import Metrics

log = logging.getLogger(__name__)
TASK_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
SETTLE_SECONDS = 2.0


def task_id(request: Request) -> str | None:
    """The caller's task id (``X-Task-Id``), which groups calls into one task for cost reports."""
    raw = request.headers.get("x-task-id")
    if raw is None:
        return None
    if not TASK_ID.fullmatch(raw):
        raise GatewayError(
            400, "invalid_request", "X-Task-Id: use 1-128 letters, digits, '.', '_', ':' or '-'."
        )
    return raw


def usage_event(
    principal: Principal,
    requested_model: str,
    served: Served,
    usage: Usage | None,
    prices: PriceTable,
    status: UsageStatus,
    streamed: bool,
    task: str | None,
) -> UsageEvent:
    """Priced by the model that answered (``served.model``), not the alias the client sent."""
    price = prices.price(served.model)
    cost = cost_micros(price, usage) if price is not None and usage is not None else None
    return UsageEvent(
        tenant_id=principal.tenant_id,
        team_id=principal.team_id,
        key_id=principal.key_id,
        task_id=task,
        provider=served.provider,
        requested_model=requested_model,
        model=served.model,
        input_tokens=usage.input_tokens if usage else None,
        output_tokens=usage.output_tokens if usage else None,
        cost_micros=cost,
        price_version=prices.version,
        status=status,
        streamed=streamed,
    )


def count_usage(request: Request, principal: Principal, event: UsageEvent) -> None:
    """Tokens and cost of one call, by served model (bounded: unknown names are "other")."""
    try:
        _count_usage(request, principal, event)
    except Exception as error:  # telemetry must never fail a call (ADR 0010)
        log.warning("usage not counted in metrics (%s)", type(error).__name__)


def _count_usage(request: Request, principal: Principal, event: UsageEvent) -> None:
    metrics: Metrics = request.app.state.metrics
    dispatcher = request.app.state.dispatcher
    base = {
        "tenant": principal.tenant_slug,
        "team": principal.team_slug,
        "model": dispatcher.model_label(event.model),
    }
    for direction, tokens in (("input", event.input_tokens), ("output", event.output_tokens)):
        if tokens:
            metrics.tokens.labels(**base, direction=direction).inc(tokens)
    if event.cost_micros:
        metrics.cost_micros.labels(**base).inc(event.cost_micros)


def metering_headers(event: UsageEvent | None, task: str | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if event is not None and event.cost_micros is not None:
        headers["X-Doorway-Cost"] = usd(event.cost_micros)
    if task is not None:
        headers["X-Doorway-Task-Id"] = task
    return headers


def team_budget(request: Request, principal: Principal) -> Budget | None:
    store: PolicyStore = request.app.state.policies
    team = store.get(principal.tenant_slug).teams.get(principal.team_slug)
    return team.budget if team is not None else None


async def check_budget(request: Request, principal: Principal, model: str) -> dict[str, str]:
    """Refuse (402) a team that has used its monthly budget; warn near it. Before dispatch."""
    state = request.app.state
    budget = team_budget(request, principal)
    if budget is None:
        return {}
    router: ProviderRouter = state.providers
    prices: PriceTable = state.prices
    chain = [(target.model, prices.price(target.model)) for target in router.resolve(model)]
    spend: SpendTracker = state.spend
    spent = await spend.spent(principal.team_id, month_key(datetime.now(UTC)))
    decision = budget_check(budget, spent, chain, principal.tenant_slug, principal.team_slug)
    if decision.action == "refuse":
        rule = decision.rule or "budget"
        raise GatewayError(402, "budget", decision.message, headers={"X-Doorway-Rules": rule})
    if decision.action == "warn":
        metrics: Metrics = state.metrics
        metrics.budget_warnings.labels(tenant=principal.tenant_slug, team=principal.team_slug).inc()
        return {"X-Doorway-Budget": f"warning; used={decision.used_pct}%"}
    return {}


async def settle(
    recorder: UsageRecorder, event: UsageEvent, spend: SpendTracker | None = None
) -> None:
    """Record even while the request is being cancelled, but never wait more than 2 s.

    The team's spend counter is bumped after the record is written, so Postgres (the truth the
    counter is seeded from) never lags the counter.
    """
    with anyio.CancelScope(shield=True), anyio.move_on_after(SETTLE_SECONDS):
        await recorder.record(event)
        if spend is not None and event.cost_micros:
            month = month_key(datetime.now(UTC))
            await spend.add(event.team_id, month, event.cost_micros)


async def record_stream(
    events: AsyncIterator[StreamEvent],
    *,
    recorder: UsageRecorder,
    build: Callable[[Usage | None, UsageStatus, int | None], UsageEvent],
    spend: SpendTracker | None = None,
) -> AsyncGenerator[StreamEvent]:
    """``build(usage, status, input_tokens)``: ``input_tokens`` is what a ``StreamStart`` reported
    (or None), for charging a stream that ends early."""
    usage: Usage | None = None
    input_tokens: int | None = None
    complete = False
    try:
        async for event in events:
            if isinstance(event, StreamStart):
                input_tokens = event.input_tokens
                continue  # bookkeeping only: the endpoints never see it
            if isinstance(event, StreamEnd):
                usage, complete = event.usage, True
            yield event
    finally:
        try:
            closer = getattr(events, "aclose", None)
            if closer is not None:
                # Closing the upstream may raise or hang (a reset connection after a
                # disconnect): bounded, and the record below is written either way.
                with anyio.CancelScope(shield=True), anyio.move_on_after(SETTLE_SECONDS):
                    await closer()
        finally:
            status: UsageStatus = "complete" if complete else "incomplete"
            await settle(recorder, build(usage, status, input_tokens), spend)


def metered_stream(
    request: Request,
    principal: Principal,
    requested_model: str,
    served: Served,
    task: str | None,
    events: AsyncIterator[StreamEvent],
    max_tokens: int,
) -> AsyncGenerator[StreamEvent]:
    """The endpoint's event stream, recorded exactly once when it ends.

    A stream that ends early has no usage from the provider. For a team with a budget it is
    charged the worst case: the input tokens reported at the start (when the provider reports
    them) plus the ``max_tokens`` the gateway sent, so abandoning streams can't get past a budget.
    """
    state = request.app.state
    budgeted = team_budget(request, principal) is not None

    def build(usage: Usage | None, status: UsageStatus, input_tokens: int | None) -> UsageEvent:
        event = usage_event(
            principal, requested_model, served, usage, state.prices, status, True, task
        )
        if status != "complete" and budgeted:
            price = state.prices.price(served.model)
            worst = Usage(input_tokens or 0, max_tokens)
            cost = cost_micros(price, worst) if price is not None else None
            event = replace(event, input_tokens=input_tokens, cost_micros=cost)
        note_usage(request, event)  # the call's audit end row reads it
        count_usage(request, principal, event)
        return event

    return record_stream(events, recorder=state.usage, build=build, spend=state.spend)


async def record_response(
    request: Request,
    principal: Principal,
    requested_model: str,
    served: Served,
    usage: Usage,
    task: str | None,
) -> UsageEvent:
    state = request.app.state
    event = usage_event(
        principal, requested_model, served, usage, state.prices, "complete", False, task
    )
    note_usage(request, event)
    count_usage(request, principal, event)
    await settle(state.usage, event, state.spend)
    return event
