"""Application factory. Everything the app needs is passed in, so tests can swap any part."""

import secrets
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path

import anyio
import httpx2
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from opentelemetry.sdk.trace import TracerProvider
from redis.asyncio import Redis
from starlette.routing import Route

from agent_doorway import __version__
from agent_doorway.admin.admin_keys import AdminAuthenticator, SqlAdminAuthenticator
from agent_doorway.admin.service import SqlAuthenticator
from agent_doorway.api import anthropic_compat, health, openai_compat
from agent_doorway.api.admin import routes as admin_routes
from agent_doorway.api.errors import install_error_handlers
from agent_doorway.audit.bodies import BodyStore, SqlBodyStore, purge_loop
from agent_doorway.audit.checkpoint import checkpoint_loop, load_signing_key
from agent_doorway.audit.log import AuditLog, SqlAuditLog
from agent_doorway.auth.principal import Authenticator
from agent_doorway.config import Settings, get_settings
from agent_doorway.console import routes as console_routes
from agent_doorway.console.headers import ConsoleHeaders
from agent_doorway.db.engine import make_engine, make_sessionmaker
from agent_doorway.egress.transport import TenantClients
from agent_doorway.health import PostgresProbe, Probe, RedisProbe
from agent_doorway.mcp_proxy.context import ProxyContext
from agent_doorway.mcp_proxy.endpoint import McpEndpoint
from agent_doorway.mcp_proxy.idempotency import (
    FailOpenStore,
    IdempotencyStore,
    MemoryStore,
    RedisStore,
)
from agent_doorway.mcp_proxy.server import UpstreamFactory, build_server
from agent_doorway.mcp_proxy.upstream import Upstream, open_upstream
from agent_doorway.metering.prices import PriceTable, load_prices
from agent_doorway.metering.spend import (
    FallbackSpendTracker,
    RedisSpendTracker,
    SpendTracker,
    sql_spent,
)
from agent_doorway.metering.usage import FailOpenRecorder, SqlUsageRecorder, UsageRecorder
from agent_doorway.policy.store import PolicyStore
from agent_doorway.providers.router import ProviderRouter, build_router
from agent_doorway.reliability.breaker import Breaker, RedisBreaker
from agent_doorway.reliability.dispatch import Dispatcher, breaker_config, retry_policy
from agent_doorway.reliability.failopen import FailOpenBreaker, FailOpenLimiter
from agent_doorway.reliability.ratelimit import RateLimiter, RedisLimiter
from agent_doorway.telemetry import Telemetry
from agent_doorway.telemetry.metrics import Metrics, start_metrics_server
from agent_doorway.telemetry.middleware import TelemetryMiddleware
from agent_doorway.telemetry.setup import tracer
from agent_doorway.telemetry.setup import tracer_provider as build_tracer_provider

REDIS_TIMEOUT = 1.0  # seconds, for the breaker/rate-limit Redis connection


CONSOLE_STATIC = Path(__file__).parent.parent / "console" / "static"


def create_app(
    settings: Settings | None = None,
    probes: Sequence[Probe] | None = None,
    authenticator: Authenticator | None = None,
    router: ProviderRouter | None = None,
    breaker: Breaker | None = None,
    limiter: RateLimiter | None = None,
    policy_store: PolicyStore | None = None,
    upstreams: UpstreamFactory | None = None,
    idempotency: IdempotencyStore | None = None,
    usage_recorder: UsageRecorder | None = None,
    prices: PriceTable | None = None,
    spend: SpendTracker | None = None,
    audit: AuditLog | None = None,
    bodies: BodyStore | None = None,
    tracer_provider: TracerProvider | None = None,
    metrics: Metrics | None = None,
    admin_authenticator: AdminAuthenticator | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    # Traces: exported when DOORWAY_OTEL_ENDPOINT is set (ADR 0010); metrics on their own port.
    owns_provider = tracer_provider is None
    if tracer_provider is None:
        tracer_provider = build_tracer_provider(settings)
    gateway_tracer = tracer(tracer_provider)
    metrics = metrics or Metrics()
    if policy_store is None:
        policy_store = PolicyStore(settings.policy_dir, settings.policy_reload_seconds)
        # Fail fast: a broken policy file stops startup instead of being found by a request.
        policy_store.load_all()
    owned_probes: list[PostgresProbe | RedisProbe] = []
    if probes is None:
        # Production default: probe the real dependencies, and close them on shutdown.
        owned_probes = [PostgresProbe(settings.database_url), RedisProbe(settings.redis_url)]
        probes = owned_probes
    engine = None
    sessions = None
    if (
        authenticator is None
        or usage_recorder is None
        or spend is None
        or audit is None
        or bodies is None
        or admin_authenticator is None
    ):
        # create_async_engine connects lazily, so building it here touches no network.
        engine = make_engine(settings.database_url)
        sessions = make_sessionmaker(engine)
        if authenticator is None:
            authenticator = SqlAuthenticator(sessions)
        if usage_recorder is None:
            # Recording never fails a call: a write error is a warning (ADR 0008).
            usage_recorder = FailOpenRecorder(
                SqlUsageRecorder(sessions), on_failure=metrics.usage_record_failures.inc
            )
        if audit is None:
            # Not fail-open: a call whose start row can't be written is refused (ADR 0009).
            audit = SqlAuditLog(sessions)
        if bodies is None:
            bodies = SqlBodyStore(sessions)
        if admin_authenticator is None:
            admin_authenticator = SqlAdminAuthenticator(sessions)
    # Loaded once at startup: a broken price file stops the gateway rather than a request.
    prices = prices or load_prices(settings.prices_file)
    http_client = None
    if router is None:
        # One shared HTTP client (one connection pool) for all upstream providers.
        http_client = httpx2.AsyncClient()
        router = build_router(settings, http_client)
    redis = None
    if breaker is None or limiter is None or spend is None:
        # Breaker and rate-limit state live in Redis so every replica sees the same picture.
        # Short timeouts: if Redis hangs, fail open within a second instead of stalling requests.
        redis = Redis.from_url(
            settings.redis_url, socket_connect_timeout=REDIS_TIMEOUT, socket_timeout=REDIS_TIMEOUT
        )
        if breaker is None:
            breaker = FailOpenBreaker(RedisBreaker(redis, breaker_config(settings)))
        if limiter is None:
            limiter = FailOpenLimiter(RedisLimiter(redis))
        if spend is None and sessions is not None:
            # A Redis counter per team and month, seeded from Postgres (the truth); if Redis
            # fails, spend is read from Postgres, so an outage can't let a team overspend.
            from_sql = sql_spent(sessions)
            spend = FallbackSpendTracker(RedisSpendTracker(redis, from_sql), from_sql)

    tenant_clients = None
    if upstreams is None:
        # Upstream MCP servers are reached only through egress-guarded clients, one per tenant
        # (ADR 0007). Each server's own timeout bounds a call; this one is just a ceiling.
        tenant_clients = TenantClients(settings, timeout=60.0)
        clients = tenant_clients

        def upstreams(proxy: ProxyContext) -> AbstractAsyncContextManager[Upstream]:
            return open_upstream(proxy.server, clients.get(proxy.principal.tenant_slug))

    if idempotency is None:
        # Shared through Redis when the gateway has it (every replica sees every key).
        idempotency = FailOpenStore(RedisStore(redis)) if redis is not None else MemoryStore()

    # Stateless, plain-JSON MCP: no sessions to keep, each request stands alone.
    mcp_manager = StreamableHTTPSessionManager(
        build_server(upstreams, idempotency, audit, bodies, Telemetry(gateway_tracer, metrics)),
        stateless=True,
        json_response=True,
        security_settings=None,
    )

    signing_key = (
        load_signing_key(settings.audit_signing_key_file)
        if settings.audit_signing_key_file is not None and settings.checkpoint_dir is not None
        else None  # no checkpoints: `doorway audit verify` says a rewrite can't be detected
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        close_metrics = start_metrics_server(metrics, settings.metrics_port, settings.metrics_host)
        try:
            async with mcp_manager.run(), anyio.create_task_group() as background:
                if signing_key is not None and settings.checkpoint_dir is not None:
                    background.start_soon(
                        checkpoint_loop,
                        audit,
                        settings.checkpoint_dir,
                        signing_key,
                        settings.checkpoint_interval_seconds,
                    )
                if bodies is not None:
                    # Captured bodies past their tenant's retention are deleted (and audited).
                    background.start_soon(purge_loop, bodies, settings.body_purge_interval_seconds)
                yield
                background.cancel_scope.cancel()
        finally:
            if close_metrics is not None:
                close_metrics()
            if owns_provider and tracer_provider is not None:
                tracer_provider.shutdown()  # flushes the last spans (bounded by the exporter)
        for probe in owned_probes:
            await probe.close()
        if engine is not None:
            await engine.dispose()
        if http_client is not None:
            await http_client.aclose()
        if redis is not None:
            await redis.aclose()
        if tenant_clients is not None:
            await tenant_clients.aclose()

    app = FastAPI(title="Agent Doorway", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.probes = list(probes)
    app.state.authenticator = authenticator
    app.state.providers = router
    # Exact model names from the price table and the router's chains are the only model labels.
    priced = frozenset(name for name in prices.models if not any(c in name for c in "*?["))
    app.state.dispatcher = Dispatcher(
        router,
        breaker,
        retry_policy(settings),
        tracer=gateway_tracer,
        metrics=metrics,
        known_models=priced | {"mock"},
    )
    app.state.limiter = limiter
    app.state.policies = policy_store
    app.state.idempotency = idempotency
    app.state.usage = usage_recorder
    app.state.prices = prices
    app.state.spend = spend
    app.state.audit = audit
    app.state.bodies = bodies
    app.state.metrics = metrics
    app.state.admin_authenticator = admin_authenticator
    app.state.sessions = sessions
    secret = settings.console_secret
    app.state.console_secret = (
        secret.get_secret_value().encode() if secret is not None else secrets.token_bytes(32)
    )
    app.state.tracer = gateway_tracer
    install_error_handlers(app)
    app.add_middleware(ConsoleHeaders)
    app.add_middleware(
        TelemetryMiddleware,
        tracer=gateway_tracer,
        metrics=metrics,
        routes=lambda: app.router.routes,
    )
    app.include_router(health.router)
    app.include_router(openai_compat.router)
    app.include_router(anthropic_compat.router)
    app.include_router(admin_routes.router)
    app.include_router(console_routes.router)
    app.mount("/console/static", StaticFiles(directory=CONSOLE_STATIC), name="console-static")
    mcp_endpoint = McpEndpoint(StreamableHTTPASGIApp(mcp_manager))
    app.router.routes.append(
        Route("/v1/mcp/{server}", mcp_endpoint, methods=["GET", "POST", "DELETE"])
    )
    return app
