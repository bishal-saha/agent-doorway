"""`doorway bodies` with the database calls replaced by fakes (the SQL is an integration test)."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from typer.testing import CliRunner

from agent_doorway.audit import bodies, queries
from agent_doorway.audit.bodies import CapturedBody
from agent_doorway.cli import admin
from agent_doorway.cli.main import app
from agent_doorway.config import Settings

runner = CliRunner()
TENANT = uuid.uuid4()
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    @asynccontextmanager
    async def fake_scope(_: Settings) -> AsyncIterator[Any]:
        yield object()

    async def fake_tenant_id(_: Any, slug: str) -> uuid.UUID:
        if slug != "acme":
            raise ValueError(f"No tenant {slug!r}.")
        return TENANT

    async def fake_show(_: Any, tenant_id: uuid.UUID, task_id: str) -> list[CapturedBody]:
        seen["show"] = (tenant_id, task_id)
        return [
            CapturedBody(
                tenant_id=TENANT,
                call_id=uuid.UUID(int=1),
                task_id=task_id,
                part=part,
                level="redacted",
                sha256="ab" * 32,
                content=f"{part} text [REDACTED:email]",
                captured_at=NOW,
                expires_at=NOW + timedelta(days=30),
            )
            for part in ("request", "response")
        ]

    async def fake_purge(
        _: Any, tenant_id: uuid.UUID, task_id: str | None, before: date | None, now: datetime
    ) -> int:
        seen["purge"] = (tenant_id, task_id, before)
        return 2

    monkeypatch.setattr(admin, "session_scope", fake_scope)
    monkeypatch.setattr(queries, "tenant_id", fake_tenant_id)
    monkeypatch.setattr(bodies, "show_in_session", fake_show)
    monkeypatch.setattr(bodies, "purge_in_session", fake_purge)
    return seen


def test_show_prints_each_part(fakes: dict[str, Any]) -> None:
    result = runner.invoke(app, ["bodies", "show", "--tenant", "acme", "--task-id", "t-1"])
    assert result.exit_code == 0, result.output
    assert fakes["show"] == (TENANT, "t-1")
    assert "request (redacted" in result.stdout and "response (redacted" in result.stdout
    assert "request text [REDACTED:email]" in result.stdout
    assert "expires 2026-12-31" in result.stdout


def test_show_none_found(monkeypatch: pytest.MonkeyPatch) -> None:
    async def empty(_: Any, tenant_id: uuid.UUID, task_id: str) -> list[CapturedBody]:
        return []

    monkeypatch.setattr(bodies, "show_in_session", empty)
    result = runner.invoke(app, ["bodies", "show", "--tenant", "acme", "--task-id", "t-9"])
    assert result.exit_code == 0
    assert "No captured bodies for task 't-9' in tenant acme." in result.stdout


def test_purge_prints_count(fakes: dict[str, Any]) -> None:
    args = ["bodies", "purge", "--tenant", "acme", "--task-id", "t-1", "--before", "2026-11-30"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert fakes["purge"] == (TENANT, "t-1", date(2026, 11, 30))
    assert "Purged 2 captured bodies for tenant acme." in result.stdout


def test_purge_unknown_tenant() -> None:
    result = runner.invoke(app, ["bodies", "purge", "--tenant", "nope"])
    assert result.exit_code == 1
    assert "No tenant 'nope'." in result.stderr
