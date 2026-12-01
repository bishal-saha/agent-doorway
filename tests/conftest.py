import os
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agent_doorway.api.app import create_app
from agent_doorway.audit.bodies import MemoryBodyStore
from agent_doorway.audit.log import MemoryAuditLog
from agent_doorway.auth.principal import Principal
from agent_doorway.config import Settings
from agent_doorway.metering.spend import MemorySpendTracker
from agent_doorway.metering.usage import MemoryUsageRecorder
from agent_doorway.policy.store import PolicyStore
from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter
from agent_doorway.reliability.breaker import Breaker, BreakerConfig, MemoryBreaker
from agent_doorway.reliability.ratelimit import MemoryLimiter

# A well-formed key that only the fake authenticator below knows about.
TEST_KEY = "dw_00000000_" + "t" * 43
TEST_PRINCIPAL = Principal(
    tenant_id=uuid.uuid4(),
    tenant_slug="acme",
    team_id=uuid.uuid4(),
    team_slug="support",
    key_id=uuid.uuid4(),
    key_prefix="dw_00000000",
)


class FakeAdminAuthenticator:
    """Admin keys for unit tests (none by default: the admin API refuses everyone)."""

    def __init__(self, keys: dict[str, Any]) -> None:
        self._keys = keys

    async def authenticate(self, raw: str) -> Any:
        return self._keys.get(raw)

    async def by_id(self, key_id: Any) -> Any:
        return next((a for a in self._keys.values() if a.id == key_id), None)


class FakeAuthenticator:
    """Stands in for SqlAuthenticator so unit tests need no database."""

    def __init__(self, keys: dict[str, Principal]) -> None:
        self._keys = keys

    async def authenticate(self, raw_key: str) -> Principal | None:
        return self._keys.get(raw_key)


# Plain provider variables the settings also read (see config.py).
PROVIDER_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests see only the environment they set themselves.

    A developer's shell often has ANTHROPIC_API_KEY or DOORWAY_* set; without this, a test could
    pick up a real key or a local database URL.
    """
    for name in list(os.environ):
        if name.startswith("DOORWAY_") or name in PROVIDER_ENV:
            monkeypatch.delenv(name)


@pytest.fixture
def settings() -> Settings:
    # retry_base_seconds=0: retries in unit tests happen without real waiting.
    # metrics_port=0: unit tests never open the metrics listener.
    return Settings(_env_file=None, retry_base_seconds=0, metrics_port=0)  # type: ignore[call-arg]


@pytest.fixture
def test_key() -> str:
    return TEST_KEY


@pytest.fixture
def test_principal() -> Principal:
    return TEST_PRINCIPAL


@pytest.fixture
def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_KEY}"}


@pytest.fixture
def make_client(
    settings: Settings, tmp_path_factory: pytest.TempPathFactory
) -> Callable[..., TestClient]:
    """Build a test client. Swap the providers, breaker or keys, or override settings by name:
    ``make_client(router=..., keys={...}, rate_limit_key_per_minute=2)``.

    ``policies={"acme": "guardrails:\n  level: strict\n"}`` writes policy files (by tenant slug,
    or ``_default``) into a fresh directory; ``policy_store=...`` passes a ready-made store.
    """

    def make(
        router: ProviderRouter | None = None,
        breaker: Breaker | None = None,
        keys: dict[str, Principal] | None = None,
        redis_reliability: bool = False,
        policies: dict[str, str] | None = None,
        policy_store: PolicyStore | None = None,
        upstreams: Any = None,
        usage_recorder: Any = None,
        spend: Any = None,
        audit: Any = None,
        bodies: Any = None,
        tracer_provider: Any = None,
        prices: Any = None,
        admin_authenticator: Any = None,
        **overrides: Any,
    ) -> TestClient:
        if policies is not None:
            directory = tmp_path_factory.mktemp("policies")
            for name, text in policies.items():
                (directory / f"{name}.yaml").write_text(text)
            policy_store = PolicyStore(directory)
        # redis_reliability=True: use the production defaults (breaker and limiter in Redis).
        memory = not redis_reliability
        audit = audit or MemoryAuditLog()
        app = create_app(
            settings.model_copy(update=overrides),
            probes=[],  # unit tests never touch real Postgres/Redis
            authenticator=FakeAuthenticator(keys or {TEST_KEY: TEST_PRINCIPAL}),
            router=router or ProviderRouter({"mock": MockProvider()}),
            breaker=breaker or (MemoryBreaker(BreakerConfig()) if memory else None),
            limiter=MemoryLimiter() if memory else None,
            policy_store=policy_store,
            upstreams=upstreams,
            usage_recorder=usage_recorder or MemoryUsageRecorder(),
            spend=spend or MemorySpendTracker(),
            audit=audit,
            bodies=bodies or MemoryBodyStore(audit),
            tracer_provider=tracer_provider,
            prices=prices,
            admin_authenticator=admin_authenticator or FakeAdminAuthenticator({}),
        )
        return TestClient(app)

    return make


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()


@pytest.fixture
def spans() -> tuple[Any, InMemorySpanExporter]:
    """A tracer provider that keeps finished spans in memory: ``provider, exporter``."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter
