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
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace

from agent_doorway.config import Settings
from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    Provider,
    ProviderError,
    StreamEvent,
)
from agent_doorway.providers.router import ProviderRouter
from agent_doorway.reliability.breaker import Breaker, BreakerConfig
from agent_doorway.reliability.retry import RetryPolicy, backoff_delay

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
    ) -> None:
        self._router = router
        self._breaker = breaker
        self._policy = policy
        self._sleep = sleep
        self._rand = rand

    @property
    def breaker(self) -> Breaker:
        return self._breaker

    async def _run[T](
        self, request: ChatRequest, call: Callable[[Provider, ChatRequest], Awaitable[T]]
    ) -> tuple[T, Served]:
        attempts, last = 0, None
        for target in self._router.resolve(request.model):
            name, key = target.provider.name, f"{target.provider.name}/{target.model}"
            routed = replace(request, model=target.model)
            failed: ProviderError | None = None
            for attempt in range(1, self._policy.max_attempts + 1):
                if not await self._breaker.allow(key):
                    break  # open (or another caller holds the half-open trial): next target
                attempts += 1
                try:
                    result = await call(target.provider, routed)
                except ProviderError as exc:
                    if exc.status in REQUEST_ERRORS:
                        raise
                    failed = last = exc
                    if not exc.retryable or attempt == self._policy.max_attempts:
                        break
                    await self._sleep(backoff_delay(self._policy, attempt, self._rand))
                    continue
                await self._breaker.record_success(key)
                served = Served(provider=name, model=target.model, attempts=attempts)
                return result, served
            if failed is not None and trips_breaker(failed):
                await self._breaker.record_failure(key)  # once per request, after its retries
        raise AllTargetsFailed(request.model, last, attempts)

    async def complete(self, request: ChatRequest) -> tuple[ChatResponse, Served]:
        return await self._run(request, lambda provider, routed: provider.complete(routed))

    async def stream(self, request: ChatRequest) -> tuple[AsyncGenerator[StreamEvent], Served]:
        """Start a stream; retries and fallback are possible only until its first event.

        Once a 200 and the first bytes are sent, the status can't change, so the first event is
        awaited here. An upstream that fails at once is retried (or the next target tried); one
        that fails later is reported inside the stream by the endpoint.
        """
        (events, first), served = await self._run(request, _first_event)
        return self._replay(events, first, f"{served.provider}/{served.model}"), served

    async def _replay(
        self, events: AsyncIterator[StreamEvent], first: StreamEvent, key: str
    ) -> AsyncGenerator[StreamEvent]:
        try:
            yield first
            async for event in events:
                yield event
        except ProviderError as exc:
            if trips_breaker(exc):
                await self._breaker.record_failure(key)  # failed mid-answer
            raise
        finally:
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
