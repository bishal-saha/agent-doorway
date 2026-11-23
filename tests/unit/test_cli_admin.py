"""CLI admin commands with the database replaced by fakes (the real flow is an integration test)."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError
from typer.testing import CliRunner

from agent_doorway.admin import service
from agent_doorway.cli import admin
from agent_doorway.cli.main import app
from agent_doorway.config import Settings

runner = CliRunner()


@pytest.fixture(autouse=True)
def fake_session(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def fake_scope(_: Settings) -> AsyncIterator[Any]:
        yield object()  # the fake service functions below never touch it

    monkeypatch.setattr(admin, "session_scope", fake_scope)


def test_tenants_create_calls_service(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    async def fake_create(_: Any, slug: str, name: str) -> service.TenantInfo:
        calls.append((slug, name))
        return service.TenantInfo(id=uuid.uuid4(), slug=slug, name=name)

    monkeypatch.setattr(service, "create_tenant", fake_create)
    result = runner.invoke(app, ["tenants", "create", "acme", "--name", "Acme Ltd"])
    assert result.exit_code == 0, result.output
    assert calls == [("acme", "Acme Ltd")]
    assert "acme" in result.output


def test_keys_create_prints_key_once(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = "dw_1a2b3c4d_" + "x" * 43

    async def fake_create(_: Any, tenant: str, team: str, name: str) -> service.CreatedKey:
        return service.CreatedKey(
            id=uuid.uuid4(), prefix="dw_1a2b3c4d", raw=raw, tenant_slug=tenant, team_slug=team
        )

    monkeypatch.setattr(service, "create_key", fake_create)
    result = runner.invoke(app, ["keys", "create", "acme", "support", "--name", "bot"])
    assert result.exit_code == 0, result.output
    # stdout carries only the key, so scripts can capture it: KEY=$(doorway keys create ...)
    assert result.stdout.strip() == raw
    assert "shown only once" in result.stderr
    assert result.output.count(raw) == 1


def test_admin_error_exits_1_with_message(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_create(_: Any, tenant: str, slug: str) -> service.TeamInfo:
        raise service.NotFound(f"tenant {tenant!r} not found")

    monkeypatch.setattr(service, "create_team", fake_create)
    result = runner.invoke(app, ["teams", "create", "nobody", "support"])
    assert result.exit_code == 1
    assert "tenant 'nobody' not found" in result.stderr
    assert "Traceback" not in result.output


def test_invalid_slug_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    result = runner.invoke(app, ["tenants", "create", "Bad_Slug", "--name", "x"])
    assert result.exit_code == 1
    assert "invalid slug" in result.stderr


def test_keys_list_shows_prefix_not_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_list(_: Any, tenant: str) -> list[service.KeyInfo]:
        now = datetime(2026, 11, 23, tzinfo=UTC)
        return [
            service.KeyInfo("dw_1a2b3c4d", "bot", "support", now, None),
            service.KeyInfo("dw_99990000", "old", "support", now, now),
        ]

    monkeypatch.setattr(service, "list_keys", fake_list)
    result = runner.invoke(app, ["keys", "list", "acme"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert "dw_1a2b3c4d" in lines[1] and "active" in lines[1]
    assert "dw_99990000" in lines[2] and "revoked" in lines[2]


def test_keys_revoke_calls_service(monkeypatch: pytest.MonkeyPatch) -> None:
    revoked: list[str] = []

    async def fake_revoke(_: Any, prefix: str) -> None:
        revoked.append(prefix)

    monkeypatch.setattr(service, "revoke_key", fake_revoke)
    result = runner.invoke(app, ["keys", "revoke", "dw_1a2b3c4d"])
    assert result.exit_code == 0, result.output
    assert revoked == ["dw_1a2b3c4d"]


def test_db_upgrade_runs_migrations(monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []

    async def fake_upgrade(url: str) -> None:
        urls.append(url)

    monkeypatch.setattr(admin, "upgrade", fake_upgrade)
    result = runner.invoke(app, ["db", "upgrade"])
    assert result.exit_code == 0, result.output
    assert urls == [Settings().database_url]


def test_database_error_is_one_line_without_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    # E.g. Postgres is down, or `doorway db upgrade` was never run.
    async def fake_create(_: Any, slug: str, name: str) -> service.TenantInfo:
        raise OperationalError("SELECT 1", {}, Exception("password=Sup3rS3cret refused"))

    monkeypatch.setattr(service, "create_tenant", fake_create)
    result = runner.invoke(app, ["tenants", "create", "acme", "--name", "Acme"])
    assert result.exit_code == 1
    assert "database error (OperationalError)" in result.stderr
    assert "doorway db upgrade" in result.stderr
    assert "Sup3rS3cret" not in result.output
    assert "Traceback" not in result.output


def test_db_upgrade_unreachable_database_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_upgrade(url: str) -> None:
        raise ConnectionRefusedError("connect failed")

    monkeypatch.setattr(admin, "upgrade", fake_upgrade)
    result = runner.invoke(app, ["db", "upgrade"])
    assert result.exit_code == 1
    assert "database error (ConnectionRefusedError)" in result.stderr
    assert "Traceback" not in result.output
