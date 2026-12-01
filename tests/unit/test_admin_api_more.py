"""Admin API, part two: policies, usage, budgets, blocks, audit view and verify, body purge."""

import hashlib
import os
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agent_doorway.admin import policies, service, views
from agent_doorway.admin.admin_keys import AdminPrincipal
from agent_doorway.admin.views import BudgetRow
from agent_doorway.audit import bodies
from agent_doorway.audit import verify as verify_module
from agent_doorway.audit.chain import AuditRow, ChainReport, Problem
from agent_doorway.audit.verify import VerifyResult
from agent_doorway.metering import report
from agent_doorway.metering.report import UsageRow

API = "/admin/api/v1"
ADMIN = "dwa_0000aaaa_" + "a" * 43
ACTOR = AdminPrincipal(uuid.uuid4(), "dwa_0000aaaa", "ops")
HEADERS = {"Authorization": f"Bearer {ADMIN}"}
GOOD = 'version: 1\nmodels: ["mock"]\n'
BAD = "version: 1\nguardrail:\n  level: strict\n"  # typo: guardrails
ECHO_MARKER = "zebra-umbrella-7731"


class FakeAdmin:
    async def authenticate(self, raw: str) -> AdminPrincipal | None:
        return ACTOR if raw == ADMIN else None


class FakeSessions:
    @asynccontextmanager
    async def begin(self) -> AsyncIterator[Any]:
        yield object()

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[Any]:
        yield object()


@pytest.fixture
def client(make_client: Callable[..., TestClient], tmp_path: Path) -> TestClient:
    c = make_client(admin_authenticator=FakeAdmin(), policies={"acme": GOOD})
    c.app.state.sessions = FakeSessions()  # type: ignore[attr-defined]
    return c


# --- policies, at the service layer (real files) ------------------------------------------------


def test_validate_never_echoes_values() -> None:
    errors = policies.validate_policy(f"version: 1\nmodels: {ECHO_MARKER}\n", "acme")
    assert errors and all(ECHO_MARKER not in e for e in errors)
    assert policies.validate_policy(GOOD, "acme") == []


@pytest.mark.anyio
async def test_apply_is_atomic_and_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audited: list[Any] = []

    async def append(session: Any, entry: Any, now: Any) -> None:
        audited.append(entry)

    async def tenant_id(session: Any, slug: str) -> uuid.UUID:
        return uuid.UUID(int=7)

    monkeypatch.setattr(policies, "append_in_session", append)
    monkeypatch.setattr(policies, "_tenant_id", tenant_id)
    path = tmp_path / "acme.yaml"
    path.write_text(GOOD)
    with pytest.raises(service.AdminError):
        await policies.apply_policy(object(), tmp_path, "acme", BAD, ACTOR, datetime.now(UTC))
    assert path.read_text() == GOOD and audited == []  # a bad policy changes nothing
    new = GOOD + "pii:\n  redact: true\n"
    digest = await policies.apply_policy(object(), tmp_path, "acme", new, ACTOR, datetime.now(UTC))
    assert path.read_text() == new
    assert digest == hashlib.sha256(new.encode()).hexdigest()
    assert audited[0].event == "admin.policy_applied" and digest in audited[0].detail
    assert os.listdir(tmp_path) == ["acme.yaml"]  # no temporary file left


@pytest.mark.anyio
@pytest.mark.parametrize("slug", ["../x", "a/b", "_default", "UPPER"])
async def test_apply_refuses_bad_slug(tmp_path: Path, slug: str) -> None:
    with pytest.raises(service.AdminError):
        await policies.apply_policy(object(), tmp_path, slug, GOOD, ACTOR, datetime.now(UTC))
    assert os.listdir(tmp_path) == []


@pytest.mark.anyio
async def test_apply_without_policy_dir_is_conflict() -> None:
    with pytest.raises(service.Conflict):
        await policies.apply_policy(object(), None, "acme", GOOD, ACTOR, datetime.now(UTC))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --- routes ---------------------------------------------------------------------------------------


def test_policy_routes(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    got = client.get(f"{API}/tenants/acme/policy", headers=HEADERS)
    assert got.status_code == 200 and got.json()["yaml"] == GOOD
    bad = client.post(
        f"{API}/policies/validate", json={"tenant": "acme", "yaml": BAD}, headers=HEADERS
    )
    assert bad.json()["valid"] is False and bad.json()["errors"]
    seen: dict[str, Any] = {}

    async def apply(
        session: Any, policy_dir: Any, tenant: str, text: str, actor: Any, now: Any
    ) -> str:
        seen["apply"] = (tenant, text, actor)
        return "f" * 64

    monkeypatch.setattr(policies, "apply_policy", apply)
    put = client.put(f"{API}/tenants/acme/policy", json={"yaml": GOOD}, headers=HEADERS)
    assert put.status_code == 200 and put.json() == {"sha256": "f" * 64}
    assert seen["apply"] == ("acme", GOOD, ACTOR)


def test_usage_and_task_routes(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    row = UsageRow("support", 2, 0, 8, 14, 36_000, 0)

    async def usage_report(_: Any, tenant: str, **kw: Any) -> list[UsageRow]:
        assert kw == {"team": None, "since": date(2026, 12, 1), "until": None, "by": "task"}
        return [row]

    async def task_cost(_: Any, tenant: str, task_id: str) -> UsageRow | None:
        return row if task_id == "t-1" else None

    monkeypatch.setattr(report, "usage_report", usage_report)
    monkeypatch.setattr(report, "task_cost", task_cost)
    usage = client.get(f"{API}/tenants/acme/usage?by=task&since=2026-12-01", headers=HEADERS)
    assert usage.json()[0]["cost_usd"] == "0.036000"
    assert client.get(f"{API}/tenants/acme/tasks/t-1", headers=HEADERS).json()["calls"] == 2
    assert client.get(f"{API}/tenants/acme/tasks/nope", headers=HEADERS).status_code == 404


def test_budgets_show_spent_and_pct(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def budgets(_: Any, store: Any, tenant: str, month: str) -> list[BudgetRow]:
        return [BudgetRow("budgeted", Decimal("0.05"), Decimal("0.5"), Decimal("0.054"), 108)]

    monkeypatch.setattr(views, "budgets", budgets)
    body = client.get(f"{API}/tenants/acme/budgets", headers=HEADERS).json()
    assert body == [
        {
            "team": "budgeted",
            "monthly_usd": "0.05",
            "warn_at": "0.5",
            "spent_usd": "0.054",
            "used_pct": 108,
        }
    ]


def row(seq: int, **fields: Any) -> AuditRow:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.UUID(int=7),
        "seq": seq,
        "created_at": datetime(2026, 12, 1, tzinfo=UTC),
        "event": "request.refused",
        "action": "block",
        "rules": ("models.not_allowed",),
        "prompt_sha256": "a" * 64,
        "row_hash": "b" * 64,
    }
    values.update(fields)
    return AuditRow(**values)


def test_blocks_newest_first_and_limited(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def recent_blocks(_: Any, tenant: str, limit: int) -> list[AuditRow]:
        return [row(9), row(4)][:limit]

    monkeypatch.setattr(views, "recent_blocks", recent_blocks)
    body = client.get(f"{API}/tenants/acme/blocks?limit=1", headers=HEADERS).json()
    assert [b["seq"] for b in body] == [9]
    assert body[0]["prompt_sha256"] == "a" * 12  # short hashes, as in the CLI
    assert client.get(f"{API}/tenants/acme/blocks?limit=501", headers=HEADERS).status_code == 400


def test_verify_route_matches_cli(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def verify_tenant(_: Any, tenant: str, **kw: Any) -> VerifyResult:
        report_ = ChainReport(rows=6, head_seq=6, head_hash="c" * 64)
        report_.problems.append(Problem(2, "hash_mismatch", "the row changed after it was written"))
        return VerifyResult(uuid.UUID(int=7), report_, list(report_.problems), 1, 6, True)

    monkeypatch.setattr(verify_module, "verify_tenant", verify_tenant)
    body = client.post(f"{API}/tenants/acme/audit/verify", headers=HEADERS).json()
    assert body["ok"] is False and body["rows"] == 6
    assert body["problems"] == [
        {"seq": 2, "kind": "hash_mismatch", "detail": "the row changed after it was written"}
    ]
    assert body["checkpoints"] == 1 and body["checkpoints_checked"] is True


def test_purge_route_audited(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def tenant_id(_: Any, slug: str) -> uuid.UUID:
        return uuid.UUID(int=7)

    async def purge_in_session(
        _: Any, tid: uuid.UUID, task: Any, before: Any, now: Any, actor: Any = None
    ) -> int:
        seen["purge"] = (tid, task, before)
        return 2

    from agent_doorway.audit import queries

    monkeypatch.setattr(queries, "tenant_id", tenant_id)
    monkeypatch.setattr(bodies, "purge_in_session", purge_in_session)
    r = client.post(
        f"{API}/tenants/acme/bodies/purge",
        json={"task_id": "t-1", "before": "2026-11-30"},
        headers=HEADERS,
    )
    assert r.json() == {"purged": 2}
    assert seen["purge"] == (uuid.UUID(int=7), "t-1", date(2026, 11, 30))
