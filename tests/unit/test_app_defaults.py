from fastapi.testclient import TestClient

from agent_doorway.api.app import create_app
from agent_doorway.config import Settings
from agent_doorway.providers.mock import MockProvider
from agent_doorway.reliability.failopen import FailOpenBreaker, FailOpenLimiter


def test_default_app_starts_and_stops(settings: Settings) -> None:
    # No authenticator/router/probes passed: the production defaults are built. Nothing connects
    # until a request needs it, so start-up and shutdown work without Postgres or Redis.
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert isinstance(app.state.providers.resolve("mock")[0].provider, MockProvider)
        assert [probe.name for probe in app.state.probes] == ["postgres", "redis"]


def test_default_app_builds_redis_reliability(settings: Settings) -> None:
    app = create_app(settings)
    assert isinstance(app.state.limiter, FailOpenLimiter)
    assert isinstance(app.state.dispatcher.breaker, FailOpenBreaker)


def test_default_app_builds_redis_idempotency(settings: Settings) -> None:
    from agent_doorway.mcp_proxy.idempotency import FailOpenStore, MemoryStore, RedisStore

    app = create_app(settings)
    assert isinstance(app.state.idempotency, FailOpenStore)
    assert isinstance(app.state.idempotency._inner, RedisStore)
    from agent_doorway.metering.spend import FallbackSpendTracker, MemorySpendTracker
    from agent_doorway.reliability.breaker import BreakerConfig, MemoryBreaker
    from agent_doorway.reliability.ratelimit import MemoryLimiter

    assert isinstance(app.state.spend, FallbackSpendTracker)  # Redis counter, Postgres fallback
    memory = create_app(
        settings,
        breaker=MemoryBreaker(BreakerConfig()),
        limiter=MemoryLimiter(),
        spend=MemorySpendTracker(),
        probes=[],
    )
    assert isinstance(memory.state.idempotency, MemoryStore)  # no Redis configured in this app
