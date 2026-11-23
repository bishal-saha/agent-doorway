import uuid
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient

from agent_doorway.api.app import create_app
from agent_doorway.auth.principal import Principal
from agent_doorway.config import Settings
from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter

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


class FakeAuthenticator:
    """Stands in for SqlAuthenticator so unit tests need no database."""

    def __init__(self, keys: dict[str, Principal]) -> None:
        self._keys = keys

    async def authenticate(self, raw_key: str) -> Principal | None:
        return self._keys.get(raw_key)


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.fixture
def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_KEY}"}


@pytest.fixture
def make_client(settings: Settings) -> Callable[..., TestClient]:
    """Build a test client; pass a router to swap the providers (e.g. one that fails)."""

    def make(router: ProviderRouter | None = None) -> TestClient:
        app = create_app(
            settings,
            probes=[],  # unit tests never touch real Postgres/Redis
            authenticator=FakeAuthenticator({TEST_KEY: TEST_PRINCIPAL}),
            router=router or ProviderRouter({"mock": MockProvider()}),
        )
        return TestClient(app)

    return make


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()
