"""`doorway usage` with the report queries replaced by fakes (the SQL is an integration test)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError
from typer.testing import CliRunner

from agent_doorway.cli import admin
from agent_doorway.cli.main import app
from agent_doorway.config import Settings
from agent_doorway.metering import report
from agent_doorway.metering.report import UsageRow

runner = CliRunner()


@pytest.fixture(autouse=True)
def fake_session(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def fake_scope(_: Settings) -> AsyncIterator[Any]:
        yield object()

    monkeypatch.setattr(admin, "session_scope", fake_scope)


def row(key: str, cost: int, **extra: Any) -> UsageRow:
    values: dict[str, Any] = {
        "key": key,
        "calls": 2,
        "incomplete": 0,
        "input_tokens": 8,
        "output_tokens": 14,
        "cost_micros": cost,
        "unpriced_calls": 0,
    }
    values.update(extra)
    return UsageRow(**values)


def test_report_table(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake_report(_: Any, tenant: str, **kwargs: Any) -> list[UsageRow]:
        seen.update(kwargs, tenant=tenant)
        return [row("ticket-1", 36_000), row("ticket-2", 18_000, calls=1, incomplete=1)]

    monkeypatch.setattr(report, "usage_report", fake_report)
    args = ["usage", "report", "--tenant", "acme", "--by", "task", "--since", "2026-12-01"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert seen == {
        "tenant": "acme",
        "team": None,
        "since": date(2026, 12, 1),
        "until": None,
        "by": "task",
    }
    lines = result.stdout.splitlines()
    assert lines[0].split() == [
        "TASK",
        "CALLS",
        "INCOMPLETE",
        "INPUT",
        "OUTPUT",
        "UNPRICED",
        "COST_USD",
    ]
    assert lines[1].split() == ["ticket-1", "2", "0", "8", "14", "0", "0.036000"]
    assert lines[-1].split() == ["TOTAL", "3", "1", "16", "28", "0", "0.054000"]


def test_task_shows_calls_tokens_cost_models(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_task(_: Any, tenant: str, task_id: str) -> UsageRow | None:
        return row(task_id, 54_000, calls=3, models=("mock",), unpriced_calls=1)

    monkeypatch.setattr(report, "task_cost", fake_task)
    result = runner.invoke(app, ["usage", "task", "--tenant", "acme", "ticket-42"])
    assert result.exit_code == 0, result.output
    assert "Task ticket-42 (tenant acme)" in result.stdout
    assert "$0.054000" in result.stdout
    assert "mock" in result.stdout
    assert "1 call has no price" in result.stdout


def test_task_not_found_exit_1(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_task(_: Any, tenant: str, task_id: str) -> UsageRow | None:
        return None

    monkeypatch.setattr(report, "task_cost", fake_task)
    result = runner.invoke(app, ["usage", "task", "--tenant", "acme", "nope"])
    assert result.exit_code == 1
    assert "No usage recorded for task 'nope' in tenant acme." in result.stderr


def test_db_error_hides_details(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_report(_: Any, tenant: str, **kwargs: Any) -> list[UsageRow]:
        raise OperationalError("SELECT 1", {}, Exception("password=Sup3rS3cret refused"))

    monkeypatch.setattr(report, "usage_report", fake_report)
    result = runner.invoke(app, ["usage", "report", "--tenant", "acme"])
    assert result.exit_code == 1
    assert "database error (OperationalError)" in result.stderr
    assert "Sup3rS3cret" not in result.output


def test_bad_date_is_usage_error() -> None:
    result = runner.invoke(app, ["usage", "report", "--tenant", "acme", "--since", "1/12/2026"])
    assert result.exit_code == 2
