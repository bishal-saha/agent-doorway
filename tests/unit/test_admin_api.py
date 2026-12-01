"""The admin API's routing, auth and error shapes, with the service layer replaced by fakes (the
SQL itself is covered by the integration tests)."""

import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from agent_doorway.admin import service
from agent_doorway.admin.admin_keys import AdminPrincipal
from agent_doorway.admin.service import (
    AlreadyExists,
    CreatedKey,
    KeyInfo,
    NotFound,
    TeamInfo,
    TenantInfo,
)
from agent_doorway.audit.log import AuditUnavailable

ADMIN = "dwa_0000aaaa_" + "a" * 43
ADMIN_PRINCIPAL = AdminPrincipal(id=uuid.uuid4(), prefix="dwa_0000aaaa", name="ops")


class FakeAdminAuthenticator:
    def __init__(self, keys: dict[str, AdminPrincipal]) -> None:
        self.keys = keys

    async def authenticate(self, raw: str) -> AdminPrincipal | None:
        return self.keys.get(raw)


API = "/admin/api/v1"
HEADERS = {"Authorization": f"Bearer {ADMIN}"}
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class FakeSessions:
    @asynccontextmanager
    async def begin(self) -> AsyncIterator[Any]:
        yield object()

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[Any]:
        yield object()


@pytest.fixture
def admin_client(make_client: Callable[..., TestClient]) -> TestClient:
    client = make_client(admin_authenticator=FakeAdminAuthenticator({ADMIN: ADMIN_PRINCIPAL}))
    client.app.state.sessions = FakeSessions()  # type: ignore[attr-defined]
    return client


def test_routes_call_the_service_layer(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    tenant = TenantInfo(uuid.uuid4(), "acme", "Acme")

    async def list_tenants(_: Any) -> list[TenantInfo]:
        return [tenant]

    async def create_tenant(_: Any, slug: str, name: str) -> TenantInfo:
        seen["tenant"] = (slug, name)
        return tenant

    async def list_teams(_: Any, tenant_slug: str) -> list[TeamInfo]:
        return [TeamInfo(uuid.uuid4(), tenant_slug, "support")]

    async def create_team(_: Any, tenant_slug: str, slug: str) -> TeamInfo:
        seen["team"] = (tenant_slug, slug)
        return TeamInfo(uuid.uuid4(), tenant_slug, slug)

    async def list_keys(_: Any, tenant_slug: str) -> list[KeyInfo]:
        return [KeyInfo("dw_00000000", "agent", "support", NOW, None)]

    async def create_key(
        _: Any, tenant_slug: str, team: str, name: str, actor: Any = None
    ) -> CreatedKey:
        seen["key"] = (tenant_slug, team, name, actor)
        return CreatedKey(uuid.uuid4(), "dw_11111111", "dw_11111111_" + "k" * 43, tenant_slug, team)

    async def revoke_key(_: Any, prefix: str, actor: Any = None) -> None:
        seen["revoked"] = (prefix, actor)

    for name, fn in locals().copy().items():
        if callable(fn) and name in {
            "list_tenants",
            "create_tenant",
            "list_teams",
            "create_team",
            "list_keys",
            "create_key",
            "revoke_key",
        }:
            monkeypatch.setattr(service, name, fn)

    c = admin_client
    assert c.get(f"{API}/tenants", headers=HEADERS).json() == [{"slug": "acme", "name": "Acme"}]
    r = c.post(f"{API}/tenants", json={"slug": "acme", "name": "Acme"}, headers=HEADERS)
    assert r.status_code == 201 and seen["tenant"] == ("acme", "Acme")
    assert c.get(f"{API}/tenants/acme/teams", headers=HEADERS).json() == [
        {"tenant": "acme", "slug": "support"}
    ]
    r = c.post(f"{API}/tenants/acme/teams", json={"slug": "ops"}, headers=HEADERS)
    assert r.status_code == 201 and seen["team"] == ("acme", "ops")
    keys = c.get(f"{API}/tenants/acme/keys", headers=HEADERS).json()
    assert keys == [
        {
            "prefix": "dw_00000000",
            "name": "agent",
            "team": "support",
            "created_at": "2026-12-01T12:00:00Z",
            "revoked_at": None,
        }
    ]
    r = c.post(f"{API}/tenants/acme/keys", json={"team": "support", "name": "bot"}, headers=HEADERS)
    assert r.status_code == 201
    assert r.json()["key"].startswith("dw_11111111_") and r.json()["prefix"] == "dw_11111111"
    assert seen["key"][:3] == ("acme", "support", "bot") and seen["key"][3] == ADMIN_PRINCIPAL
    assert c.delete(f"{API}/keys/dw_11111111", headers=HEADERS).status_code == 204
    assert seen["revoked"] == ("dw_11111111", ADMIN_PRINCIPAL)


def test_created_key_shown_once(admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def list_keys(_: Any, tenant_slug: str) -> list[KeyInfo]:
        return [KeyInfo("dw_11111111", "bot", "support", NOW, None)]

    monkeypatch.setattr(service, "list_keys", list_keys)
    body = admin_client.get(f"{API}/tenants/acme/keys", headers=HEADERS).json()
    assert "key" not in body[0]


@pytest.mark.parametrize(
    ("error", "status", "kind"),
    [
        (NotFound("tenant 'nope' not found"), 404, "not_found_error"),
        (AlreadyExists("tenant 'acme' already exists"), 409, "conflict_error"),
        (AuditUnavailable("x"), 503, "api_error"),
    ],
)
def test_not_found_and_conflict_shapes(
    admin_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status: int,
    kind: str,
) -> None:
    async def failing(*_: Any, **__: Any) -> None:
        raise error

    monkeypatch.setattr(service, "create_tenant", failing)
    r = admin_client.post(f"{API}/tenants", json={"slug": "acme", "name": "A"}, headers=HEADERS)
    assert r.status_code == status
    assert set(r.json()) == {"error"} and r.json()["error"]["type"] == kind


def test_bad_slug_is_400(admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def create_tenant(_: Any, slug: str, name: str) -> TenantInfo:
        raise service.AdminError("slug must be 2-39 lowercase letters, digits or hyphens")

    monkeypatch.setattr(service, "create_tenant", create_tenant)
    r = admin_client.post(f"{API}/tenants", json={"slug": "../x", "name": "A"}, headers=HEADERS)
    assert r.status_code == 400


def fill(path: str) -> str:
    return (
        path.replace("{tenant}", "acme")
        .replace("{prefix}", "dw_00000000")
        .replace("{task_id}", "t-1")
    )


def test_every_admin_route_requires_admin_and_is_documented(admin_client: TestClient) -> None:
    from agent_doorway.api.admin.routes import router

    # The admin router itself (FastAPI wraps included routers, so app.routes doesn't list them);
    # the schema and the live 401 come from the app.
    schema = admin_client.get("/openapi.json").json()
    routes = [r for r in router.routes if isinstance(r, APIRoute)]
    assert routes
    for route in routes:
        documented = schema["paths"][route.path]
        for method in route.methods:
            operation = documented[method.lower()]
            assert {"AdminKey": []} in operation.get("security", []), (method, route.path)
            assert "admin" in operation["tags"]
            response = admin_client.request(method, fill(route.path), json={})
            assert response.status_code == 401, (method, route.path)
    assert schema["components"]["securitySchemes"]["AdminKey"]["scheme"] == "bearer"
