"""The whole key lifecycle through the real CLI and a real Postgres (needs Docker)."""

import asyncio
from collections.abc import Iterator

import pytest
from typer.testing import CliRunner

from agent_doorway.admin.service import SqlAuthenticator
from agent_doorway.auth.principal import Principal
from agent_doorway.cli.main import app
from agent_doorway.config import get_settings
from agent_doorway.db.engine import make_engine, make_sessionmaker

pytestmark = pytest.mark.integration
runner = CliRunner()


@pytest.fixture
def cli_env(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("DOORWAY_DATABASE_URL", database_url)
    get_settings.cache_clear()
    yield database_url
    get_settings.cache_clear()


def authenticate(url: str, raw: str) -> Principal | None:
    async def run() -> Principal | None:
        engine = make_engine(url)
        try:
            return await SqlAuthenticator(make_sessionmaker(engine)).authenticate(raw)
        finally:
            await engine.dispose()

    return asyncio.run(run())


def invoke(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.stdout


def test_cli_full_flow(cli_env: str) -> None:
    invoke("db", "upgrade")
    invoke("tenants", "create", "acme", "--name", "Acme Ltd")
    invoke("teams", "create", "acme", "support")
    raw = invoke("keys", "create", "acme", "support", "--name", "bot").strip()

    principal = authenticate(cli_env, raw)
    assert principal is not None
    assert (principal.tenant_slug, principal.team_slug) == ("acme", "support")

    invoke("keys", "revoke", principal.key_prefix)
    assert authenticate(cli_env, raw) is None
    assert "revoked" in invoke("keys", "list", "acme")
