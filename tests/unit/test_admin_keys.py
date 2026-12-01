"""Admin keys: their own shape and scope. A tenant key on the admin API is refused exactly like
no key at all."""

import hashlib
import re
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from agent_doorway.admin import admin_keys
from agent_doorway.admin.admin_keys import AdminKeyInfo, AdminPrincipal, CreatedAdminKey
from agent_doorway.auth.admin import generate_admin_key, looks_like_admin_key
from agent_doorway.cli import admin as cli_admin
from agent_doorway.cli.main import app as cli
from agent_doorway.config import Settings

ADMIN = "dwa_0000aaaa_" + "a" * 43
ADMIN_PRINCIPAL = AdminPrincipal(id=uuid.uuid4(), prefix="dwa_0000aaaa", name="ops")
WHOAMI = "/admin/api/v1/whoami"
INVALID = {"error": {"type": "authentication_error", "message": "Invalid admin key."}}


class FakeAdminAuthenticator:
    def __init__(self, keys: dict[str, AdminPrincipal]) -> None:
        self.keys = keys

    async def authenticate(self, raw: str) -> AdminPrincipal | None:
        return self.keys.get(raw)


def test_admin_key_shape() -> None:
    new = generate_admin_key()
    assert re.fullmatch(r"dwa_[0-9a-f]{8}_[A-Za-z0-9_-]{43}", new.raw)
    assert new.prefix == new.raw[:12]
    assert new.key_hash == hashlib.sha256(new.raw.encode()).hexdigest()
    assert looks_like_admin_key(new.raw)
    assert not looks_like_admin_key("dw_0000aaaa_" + "a" * 43)  # a tenant key's shape


def client_with(
    make_client: Callable[..., TestClient], keys: dict[str, AdminPrincipal]
) -> TestClient:
    return make_client(admin_authenticator=FakeAdminAuthenticator(keys))


def test_whoami_with_admin_key(make_client: Callable[..., TestClient]) -> None:
    client = client_with(make_client, {ADMIN: ADMIN_PRINCIPAL})
    response = client.get(WHOAMI, headers={"Authorization": f"Bearer {ADMIN}"})
    assert response.status_code == 200
    assert response.json() == {"prefix": "dwa_0000aaaa", "name": "ops"}


@pytest.mark.parametrize("header", [None, "Bearer nope", "Basic abc", "Bearer " + ADMIN + "x"])
def test_missing_or_bad_admin_key_401(
    make_client: Callable[..., TestClient], header: str | None
) -> None:
    client = client_with(make_client, {ADMIN: ADMIN_PRINCIPAL})
    headers = {"Authorization": header} if header else {}
    response = client.get(WHOAMI, headers=headers)
    assert response.status_code == 401
    assert response.json() == INVALID


def test_tenant_key_refused_on_admin_api(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    client = client_with(make_client, {ADMIN: ADMIN_PRINCIPAL})
    response = client.get(WHOAMI, headers=auth_headers)  # a valid tenant key
    assert response.status_code == 401
    assert response.json() == INVALID


def test_revoked_admin_key_refused(make_client: Callable[..., TestClient]) -> None:
    client = client_with(make_client, {})  # the authenticator no longer knows it
    response = client.get(WHOAMI, headers={"Authorization": f"Bearer {ADMIN}"})
    assert response.status_code == 401


runner = CliRunner()


@pytest.fixture
def fake_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def scope(_: Settings) -> AsyncIterator[Any]:
        yield object()

    monkeypatch.setattr(cli_admin, "session_scope", scope)


def test_cli_admin_keys_create_list_revoke(
    monkeypatch: pytest.MonkeyPatch, fake_scope: None
) -> None:
    raw = "dwa_1234abcd_" + "b" * 43
    seen: dict[str, Any] = {}

    async def create(_: Any, name: str) -> CreatedAdminKey:
        return CreatedAdminKey(id=uuid.uuid4(), prefix=raw[:12], raw=raw, name=name)

    async def listing(_: Any) -> list[AdminKeyInfo]:
        return [
            AdminKeyInfo(
                prefix=raw[:12],
                name="ops",
                created_at=datetime(2026, 12, 1, tzinfo=UTC),
                revoked_at=None,
            )
        ]

    async def revoke(_: Any, prefix: str) -> None:
        seen["revoked"] = prefix

    monkeypatch.setattr(admin_keys, "create_admin_key", create)
    monkeypatch.setattr(admin_keys, "list_admin_keys", listing)
    monkeypatch.setattr(admin_keys, "revoke_admin_key", revoke)
    created = runner.invoke(cli, ["admin-keys", "create", "ops"])
    assert created.exit_code == 0, created.output
    assert created.stdout.strip() == raw  # only the key on stdout, notes on stderr
    listed = runner.invoke(cli, ["admin-keys", "list"])
    assert "dwa_1234abcd" in listed.stdout and raw not in listed.stdout
    assert runner.invoke(cli, ["admin-keys", "revoke", "dwa_1234abcd"]).exit_code == 0
    assert seen["revoked"] == "dwa_1234abcd"
