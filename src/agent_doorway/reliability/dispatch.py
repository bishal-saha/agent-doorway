"""The dispatcher: every request goes through here on its way to a provider.

For each target in the model's chain (one target for a plain model name, several for an alias):

1. ask the circuit breaker whether the provider may be called; if not, skip it at once;
2. call it; on a retryable error wait (full-jitter backoff) and try again, up to ``max_attempts``;
3. record the outcome on the breaker; on success return, otherwise move to the next target.

Breakers are per target (``provider/model``): one overloaded model doesn't block its siblings,
and a chain like ``gpt-5 → gpt-5-mini`` can skip the first while the second keeps answering.
A target that fails records **one** breaker failure per request, after its retries, and only for
errors that say the provider is unhealthy: a client's typo (404) must never take a provider down
for everyone else.

A bad request (upstream 400/413/422) would fail everywhere, so it is raised at once: no retry, no
fallback, and it doesn't count against the breaker.
"""

import asyncio
import random
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace

from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode

from agent_doorway.config import Settings
from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    Provider,
    ProviderError,
    StreamEnd,
    StreamEvent,
    Usage,
)
from agent_doorway.providers.router import ProviderRouter
from agent_doorway.reliability.breaker import Breaker, BreakerConfig
from agent_doorway.reliability.retry import RetryPolicy, backoff_delay
from agent_doorway.telemetry.attributes import bounded
from agent_doorway.telemetry.metrics import Metrics

PROVIDERS = ("mock", "anthropic", "openai")
BREAKER_VALUES = {"closed": 0, "half_open": 1, "open": 2}

REQUEST_ERRORS = frozenset({400, 413, 422})
# 4xx statuses that still mean "this provider is unhealthy or misconfigured" (bad upstream key,
# timeout, rate limiting). Other 4xx are the client's doing and don't count.
UNHEALTHY_4XX = frozenset({401, 403, 408, 409, 429})


def trips_breaker(exc: ProviderError) -> bool:
    return exc.status is None or exc.status >= 500 or exc.status in UNHEALTHY_4XX


@dataclass(frozen=True)
class Served:
    """Who actually answered: reported to the client in X-Doorway-* headers."""

    provider: str
    model: str
    attempts: int


class AllTargetsFailed(Exception):
    def __init__(self, model: str, last: ProviderError | None, attempts: int) -> None:
        super().__init__(f"all targets for {model!r} failed")
        self.model = model
        self.last = last  # None when every target was skipped by an open breaker
        self.attempts = attempts

    @property
    def all_open(self) -> bool:
        return self.last is None


def retry_policy(settings: Settings) -> RetryPolicy:
    return RetryPolicy(
        max_attempts=settings.retry_max_attempts,
        base_seconds=settings.retry_base_seconds,
        cap_seconds=settings.retry_cap_seconds,
    )


def breaker_config(settings: Settings) -> BreakerConfig:
    return BreakerConfig(
        failure_threshold=settings.breaker_failure_threshold,
        window_seconds=settings.breaker_window_seconds,
        cooldown_seconds=settings.breaker_cooldown_seconds,
        trial_timeout_seconds=settings.breaker_trial_timeout_seconds,
    )


type Primed = tuple[AsyncIterator[StreamEvent], StreamEvent]


class Dispatcher:
    def __init__(
        self,
        router: ProviderRouter,
        breaker: Breaker,
        policy: RetryPolicy,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rand: Callable[[], float] = random.random,
        tracer: trace.Tracer | None = None,
        metrics: Metrics | None = None,
        known_models: frozenset[str] = frozenset({"mock"}),
    ) -> None:
        self._router = router
        self._breaker = breaker
        self._policy = policy
        self._sleep = sleep
        self._rand = rand
        self._tracer = tracer or trace.NoOpTracer()
        self._metrics = metrics or Metrics()
        # Metric labels: configured models only; anything a client invented is "other" (ADR 0010).
        self._models = known_models | router.targets()
        self._aliases = router.aliases()

    @property
    def breaker(self) -> Breaker:
        return self._breaker

    def _label(self, model: str) -> str:
        return bounded(model, self._models)

    def model_label(self, model: str) -> str:
        """A model name safe to use as a metric label (configured, else "other")."""
        return self._label(model)

    def _span(self, request: ChatRequest, provider: str, model: str, attempt: int) -> trace.Span:
        """One CLIENT span per attempt, named and attributed per the OTel GenAI conventions."""
        span = self._tracer.start_span(f"chat {request.model}", kind=SpanKind.CLIENT)
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.provider.name", provider)
        span.set_attribute("gen_ai.request.model", request.model)
        span.set_attribute("gen_ai.response.model", model)
        span.set_attribute("doorway.attempt", attempt)
        return span

    def _outcome(
        self, span: trace.Span, provider: str, model: str, outcome: str, started: float | None
    ) -> None:
        span.set_attribute("doorway.outcome", outcome)
        label = self._label(model)
        self._metrics.provider_attempts.labels(
            provider=provider, model=label, outcome=outcome
        ).inc()
        if started is not None:
            self._metrics.provider_duration.labels(provider=provider, model=label).observe(
                time.monotonic() - started
            )

    async def _note_breaker(self, key: str) -> None:
        state = await self._breaker.state(key)
        target = bounded(key, {f"{p}/{m}" for p in PROVIDERS for m in self._models})
        self._metrics.breaker_state.labels(target=target).set(BREAKER_VALUES[state])

    async def _run[T](
        self,
        request: ChatRequest,
        call: Callable[[Provider, ChatRequest], Awaitable[T]],
        keep_open: bool = False,
    ) -> tuple[T, Served, trace.Span | None]:
        """``keep_open``: the successful attempt's span is returned unended (a stream ends it)."""
        attempts, last = 0, None
        chain = self._router.resolve(request.model)
        for target in chain:
            name, key = target.provider.name, f"{target.provider.name}/{target.model}"
            routed = replace(request, model=target.model)
            failed: ProviderError | None = None
            for attempt in range(1, self._policy.max_attempts + 1):
                if not await self._breaker.allow(key):
                    # Open (or another caller holds the half-open trial): next target.
                    skipped = self._span(request, name, target.model, attempts + 1)
                    self._outcome(skipped, name, target.model, "breaker_open", None)
                    skipped.end()
                    await self._note_breaker(key)
                    break
                attempts += 1
                span = self._span(request, name, target.model, attempts)
                started = time.monotonic()
                try:
                    # No exception events or descriptions: upstream messages may echo the
                    # request (ADR 0010). The type alone goes into the status below.
                    with trace.use_span(
                        span,
                        end_on_exit=False,
                        record_exception=False,
                        set_status_on_exception=False,
                    ):
                        result = await call(target.provider, routed)
                except ProviderError as exc:
                    outcome = "retryable_error" if exc.retryable else "error"
                    self._outcome(span, name, target.model, outcome, started)
                    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                    span.end()
                    if exc.status in REQUEST_ERRORS:
                        raise
                    failed = last = exc
                    if not exc.retryable or attempt == self._policy.max_attempts:
                        break
                    await self._sleep(backoff_delay(self._policy, attempt, self._rand))
                    continue
                except BaseException:
                    self._outcome(span, name, target.model, "error", started)
                    span.end()
                    raise
                await self._breaker.record_success(key)
                await self._note_breaker(key)
                self._outcome(span, name, target.model, "ok", started)
                if isinstance(result, ChatResponse):
                    _usage(span, result.usage)
                if target is not chain[0]:
                    self._metrics.fallbacks.labels(
                        requested_model=bounded(request.model, self._aliases)
                    ).inc()
                served = Served(provider=name, model=target.model, attempts=attempts)
                if keep_open:
                    return result, served, span
                span.end()
                return result, served, None
            if failed is not None and trips_breaker(failed):
                await self._breaker.record_failure(key)  # once per request, after its retries
                await self._note_breaker(key)
        raise AllTargetsFailed(request.model, last, attempts)

    async def complete(self, request: ChatRequest) -> tuple[ChatResponse, Served]:
        response, served, _ = await self._run(
            request, lambda provider, routed: provider.complete(routed)
        )
        return response, served

    async def stream(self, request: ChatRequest) -> tuple[AsyncGenerator[StreamEvent], Served]:
        """Start a stream; retries and fallback are possible only until its first event.

        Once a 200 and the first bytes are sent, the status can't change, so the first event is
        awaited here. An upstream that fails at once is retried (or the next target tried); one
        that fails later is reported inside the stream by the endpoint.
        """
        (events, first), served, span = await self._run(request, _first_event, keep_open=True)
        key = f"{served.provider}/{served.model}"
        return self._replay(events, first, key, span), served

    async def _replay(
        self,
        events: AsyncIterator[StreamEvent],
        first: StreamEvent,
        key: str,
        span: trace.Span | None = None,
    ) -> AsyncGenerator[StreamEvent]:
        """The attempt's span stays open for the whole stream and ends once, however it ends:
        "complete" with its usage, "error" when the provider failed mid-answer, "incomplete"
        when it was closed early (the client went away, or an output check stopped it)."""
        outcome = "incomplete"
        try:
            yield first
            async for event in events:
                if isinstance(event, StreamEnd) and span is not None:
                    _usage(span, event.usage)
                    outcome = "complete"
                yield event
        except ProviderError as exc:
            outcome = "error"
            if span is not None:
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            if trips_breaker(exc):
                await self._breaker.record_failure(key)  # failed mid-answer
            raise
        finally:
            if span is not None:
                span.set_attribute("doorway.stream_outcome", outcome)
                span.set_attribute("doorway.outcome", "ok" if outcome == "complete" else outcome)
                span.end()
            # Runs on normal end and when the client disconnects: closes the upstream stream too.
            close = getattr(events, "aclose", None)
            if close is not None:
                await close()


async def _first_event(provider: Provider, request: ChatRequest) -> Primed:
    events = provider.stream(request)
    try:
        return events, await anext(events)
    except StopAsyncIteration:
        raise ProviderError(provider.name, None, "provider sent an empty stream", True) from None


def _usage(span: trace.Span, usage: Usage | None) -> None:
    if usage is not None:
        span.set_attribute("gen_ai.usage.input_tokens", usage.input_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", usage.output_tokens)
