"""Phase 8 review fixes: audited purges fail closed with the API's 503, a console secret that
can't be empty or weak, persistent policies in Compose, bounded audit views, crash-safe policy
writes, JSON errors for storage failures, a CLI that never prints database error text, and
console pages that are never cached."""

import os
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from agent_doorway.admin import policies, service
from agent_doorway.admin.admin_keys import AdminPrincipal
from agent_doorway.audit import bodies, queries
from agent_doorway.audit.log import AuditUnavailable
from agent_doorway.config import Settings

API = "/admin/api/v1"
ADMIN = "dwa_0000aaaa_" + "a" * 43
ACTOR = AdminPrincipal(uuid.uuid4(), "dwa_0000aaaa", "ops")
HEADERS = {"Authorization": f"Bearer {ADMIN}"}
REPO = Path.cwd()


class Admins:
    async def authenticate(self, raw: str) -> AdminPrincipal | None:
        return ACTOR if raw == ADMIN else None

    async def by_id(self, key_id: uuid.UUID) -> AdminPrincipal | None:
        return ACTOR if key_id == ACTOR.id else None


class FakeSessions:
    @asynccontextmanager
    async def begin(self) -> AsyncIterator[Any]:
        yield object()

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[Any]:
        yield object()


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    c = make_client(admin_authenticator=Admins(), console_secret=SecretStr("s" * 32))
    c.app.state.sessions = FakeSessions()  # type: ignore[attr-defined]
    return c


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_purge_audit_failure_is_audit_unavailable_with_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries: list[Any] = []

    class Result:
        rowcount = 1

    class Session:
        async def execute(self, _: Any) -> Result:
            return Result()

    async def ok(session: Any, entry: Any, now: Any) -> None:
        entries.append(entry)

    monkeypatch.setattr(bodies, "append_in_session", ok)
    await bodies.purge_in_session(
        Session(), uuid.uuid4(), "t-1", None, datetime.now(UTC), actor=ACTOR
    )  # type: ignore[arg-type]
    assert entries[0].key_prefix == "dwa_0000aaaa"

    async def broken(*_: Any) -> None:
        raise ConnectionError("audit store gone")

    monkeypatch.setattr(bodies, "append_in_session", broken)
    with pytest.raises(AuditUnavailable):
        await bodies.purge_in_session(Session(), uuid.uuid4(), None, None, datetime.now(UTC))  # type: ignore[arg-type]


def test_purge_route_passes_the_admin_and_503s(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    async def tenant_id(_: Any, slug: str) -> uuid.UUID:
        return uuid.UUID(int=7)

    async def purge(_: Any, tid: Any, task: Any, before: Any, now: Any, actor: Any = None) -> int:
        seen["actor"] = actor
        raise AuditUnavailable("x")

    monkeypatch.setattr(queries, "tenant_id", tenant_id)
    monkeypatch.setattr(bodies, "purge_in_session", purge)
    r = client.post(f"{API}/tenants/acme/bodies/purge", json={}, headers=HEADERS)
    assert r.status_code == 503 and r.json()["error"]["type"] == "api_error"
    assert seen["actor"] == ACTOR


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_console_secret_means_unset(value: str) -> None:
    assert Settings(_env_file=None, console_secret=value).console_secret is None  # type: ignore[call-arg]


def test_weak_console_secret_refused() -> None:
    weak = "changeme"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, console_secret=weak)  # type: ignore[call-arg]
    strong = Settings(_env_file=None, console_secret="k" * 32)  # type: ignore[call-arg]
    assert strong.console_secret is not None


def test_compose_keeps_policies_in_a_volume() -> None:
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text())
    mounts = compose["services"]["gateway"]["volumes"]
    assert any(m.endswith(":/etc/doorway/policies") for m in mounts)
    assert "doorway-policies" in compose["volumes"]


def test_audit_views_read_only_the_latest_rows(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_doorway.audit.chain import AuditRow

    asked: list[Any] = []

    async def tenant_id(_: Any, slug: str) -> uuid.UUID:
        return uuid.UUID(int=7)

    async def latest_rows(
        _: Any, tid: uuid.UUID, limit: int, task_id: Any = None
    ) -> list[AuditRow]:
        asked.append((limit, task_id))
        return []

    async def whole_chain(*_: Any, **__: Any) -> Any:
        raise AssertionError("the views must not stream the whole chain")
        yield  # pragma: no cover

    monkeypatch.setattr(queries, "tenant_id", tenant_id)
    monkeypatch.setattr(queries, "latest_rows", latest_rows)
    monkeypatch.setattr(queries, "tenant_rows", whole_chain)
    assert client.get(f"{API}/tenants/acme/audit?last=20", headers=HEADERS).status_code == 200
    client.post(
        "/console/login",
        content=f"key={ADMIN}",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert client.get("/console/tenants/acme/audit").status_code == 200
    assert asked == [(20, None), (50, None)]


@pytest.mark.anyio
async def test_policy_temp_file_is_not_yaml_and_mode_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def append(*_: Any) -> None:
        return None

    async def tenant_id(_: Any, slug: str) -> uuid.UUID:
        return uuid.UUID(int=7)

    monkeypatch.setattr(policies, "append_in_session", append)
    monkeypatch.setattr(policies, "_tenant_id", tenant_id)
    seen: list[str] = []
    real = os.replace

    def spy(src: Any, dst: Any) -> None:
        seen.append(os.path.basename(src))
        real(src, dst)

    monkeypatch.setattr(policies.os, "replace", spy)
    await policies.apply_policy(
        object(), tmp_path, "acme", "version: 1\n", ACTOR, datetime.now(UTC)
    )
    assert not seen[0].endswith(".yaml")  # a crash leftover is never loaded as a policy
    assert oct((tmp_path / "acme.yaml").stat().st_mode & 0o777) == oct(0o644)


@pytest.mark.anyio
async def test_policy_write_failure_is_a_storage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def append(*_: Any) -> None:
        return None

    async def tenant_id(_: Any, slug: str) -> uuid.UUID:
        return uuid.UUID(int=7)

    def refuse(*_: Any) -> None:
        raise PermissionError("read-only file system")

    monkeypatch.setattr(policies, "append_in_session", append)
    monkeypatch.setattr(policies, "_tenant_id", tenant_id)
    monkeypatch.setattr(policies.os, "replace", refuse)
    with pytest.raises(service.StorageError):
        await policies.apply_policy(
            object(), tmp_path, "acme", "version: 1\n", ACTOR, datetime.now(UTC)
        )
    assert os.listdir(tmp_path) == []  # no temporary file left behind


def test_storage_error_is_json_503(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def apply(*_: Any) -> str:
        raise service.StorageError("could not write the policy file (PermissionError)")

    monkeypatch.setattr(policies, "apply_policy", apply)
    r = client.put(f"{API}/tenants/acme/policy", json={"yaml": "version: 1\n"}, headers=HEADERS)
    assert r.status_code == 503 and set(r.json()) == {"error"}


def test_cli_never_prints_database_error_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from typer.testing import CliRunner

    from agent_doorway.cli import admin
    from agent_doorway.cli.main import app
    from agent_doorway.config import get_settings

    @asynccontextmanager
    async def scope(_: Settings) -> AsyncIterator[Any]:
        yield object()

    async def apply(*_: Any) -> str:
        raise AuditUnavailable("OperationalError") from RuntimeError("password=Sup3rS3cret refused")

    monkeypatch.setattr(admin, "session_scope", scope)
    monkeypatch.setattr(policies, "apply_policy", apply)
    monkeypatch.setenv("DOORWAY_POLICY_DIR", str(tmp_path))
    get_settings.cache_clear()
    source = tmp_path / "p.yaml"
    source.write_text("version: 1\n")
    try:
        result = CliRunner().invoke(app, ["policy", "apply", "acme", str(source)])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 1
    assert "audit log" in result.stderr and "Sup3rS3cret" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_console_pages_are_never_cached(client: TestClient) -> None:
    for response in (client.get("/console/login"), client.get("/console/", follow_redirects=False)):
        assert response.headers["cache-control"] == "no-store"
