"""The console: admin-key login, a signed session cookie, read-only pages on the service layer,
strict security headers, and escaping everywhere."""

import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from agent_doorway.admin import service, views
from agent_doorway.admin.admin_keys import AdminPrincipal
from agent_doorway.admin.service import KeyInfo, TeamInfo, TenantInfo
from agent_doorway.admin.views import BudgetRow
from agent_doorway.audit import queries
from agent_doorway.audit import verify as verify_module
from agent_doorway.audit.chain import AuditRow, ChainReport
from agent_doorway.audit.verify import VerifyResult
from agent_doorway.console.session import COOKIE, read_session, sign_session
from agent_doorway.metering import report
from agent_doorway.metering.report import UsageRow

ADMIN = "dwa_0000aaaa_" + "a" * 43
ACTOR = AdminPrincipal(uuid.uuid4(), "dwa_0000aaaa", "ops")
TENANT_KEY = "dw_11111111_" + "s" * 43
EVIL = "<script>alert(1)</script>"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
PAGES = [
    ("/console/", "Tenants"),
    ("/console/tenants/acme", "Teams and keys"),
    ("/console/tenants/acme/usage", "Usage this month"),
    ("/console/tenants/acme/budgets", "Budgets"),
    ("/console/tenants/acme/blocks", "Recent blocks"),
    ("/console/tenants/acme/audit", "Audit log"),
]


class Admins:
    def __init__(self) -> None:
        self.active = {ACTOR.id: ACTOR}

    async def authenticate(self, raw: str) -> AdminPrincipal | None:
        return ACTOR if raw == ADMIN and ACTOR.id in self.active else None

    async def by_id(self, key_id: uuid.UUID) -> AdminPrincipal | None:
        return self.active.get(key_id)


class FakeSessions:
    @asynccontextmanager
    async def begin(self) -> AsyncIterator[Any]:
        yield object()

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[Any]:
        yield object()


def audit_row(seq: int, **fields: Any) -> AuditRow:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.UUID(int=7),
        "seq": seq,
        "created_at": NOW,
        "event": "request.refused",
        "action": "block",
        "rules": ("models.not_allowed",),
        "prompt_sha256": "a" * 64,
        "row_hash": "b" * 64,
    }
    values.update(fields)
    return AuditRow(**values)


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> None:
    async def list_tenants(_: Any) -> list[TenantInfo]:
        return [TenantInfo(uuid.uuid4(), "acme", EVIL)]

    async def list_teams(_: Any, tenant: str) -> list[TeamInfo]:
        return [TeamInfo(uuid.uuid4(), tenant, "support")]

    async def list_keys(_: Any, tenant: str) -> list[KeyInfo]:
        return [KeyInfo("dw_11111111", EVIL, "support", NOW, None)]

    async def usage_report(_: Any, tenant: str, **kw: Any) -> list[UsageRow]:
        return [UsageRow("support", 3, 0, 12, 21, 54_000, 0)]

    async def budgets(_: Any, store: Any, tenant: str, month: str) -> list[BudgetRow]:
        return [BudgetRow("budgeted", Decimal("0.05"), Decimal("0.5"), Decimal("0.054"), 108)]

    async def recent_blocks(_: Any, tenant: str, limit: int) -> list[AuditRow]:
        return [audit_row(9)]

    async def tenant_id(_: Any, slug: str) -> uuid.UUID:
        return uuid.UUID(int=7)

    async def tenant_rows(_: Any, tid: uuid.UUID, task_id: Any = None) -> Any:
        for row in [
            audit_row(1, event="call.start"),
            audit_row(2, event="call.end", action="allow"),
        ]:
            yield row

    async def verify_tenant(_: Any, tenant: str, **kw: Any) -> VerifyResult:
        return VerifyResult(uuid.UUID(int=7), ChainReport(rows=2, head_seq=2), [], 1, 2, True)

    for module, name, fn in [
        (service, "list_tenants", list_tenants),
        (service, "list_teams", list_teams),
        (service, "list_keys", list_keys),
        (report, "usage_report", usage_report),
        (views, "budgets", budgets),
        (views, "recent_blocks", recent_blocks),
        (queries, "tenant_id", tenant_id),
        (queries, "tenant_rows", tenant_rows),
        (verify_module, "verify_tenant", verify_tenant),
    ]:
        monkeypatch.setattr(module, name, fn)


@pytest.fixture
def admins() -> Admins:
    return Admins()


@pytest.fixture
def console(make_client: Callable[..., TestClient], admins: Admins, services: None) -> TestClient:
    client = make_client(admin_authenticator=admins, console_secret=SecretStr("s" * 32))
    client.app.state.sessions = FakeSessions()  # type: ignore[attr-defined]
    return client


def login(client: TestClient, key: str = ADMIN, **headers: str) -> Any:
    return client.post(
        "/console/login",
        content=f"key={key}",
        headers={"Content-Type": "application/x-www-form-urlencoded", **headers},
        follow_redirects=False,
    )


def test_login_sets_strict_httponly_cookie(console: TestClient) -> None:
    response = login(console)
    assert response.status_code == 303 and response.headers["location"] == "/console/"
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}=")
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/console" in cookie
    assert ADMIN not in cookie  # the cookie never carries the key


def test_bad_key_login_fails_same_message(console: TestClient) -> None:
    for key in ("nope", TENANT_KEY, ""):
        response = login(console, key)
        assert response.status_code == 401
        assert "Invalid admin key." in response.text and "set-cookie" not in response.headers


@pytest.mark.parametrize(("path", "heading"), PAGES)
def test_pages_require_session(console: TestClient, path: str, heading: str) -> None:
    response = console.get(path, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/console/login"


@pytest.mark.parametrize(("path", "heading"), PAGES)
def test_pages_render(console: TestClient, path: str, heading: str) -> None:
    login(console)
    response = console.get(path)
    assert response.status_code == 200 and f"<h1>{heading}" in response.text


def test_tampered_cookie_redirects(console: TestClient) -> None:
    good = sign_session(ACTOR.id, int(time.time()) + 3600, b"s" * 32)
    forged = good[:-1] + ("0" if good[-1] != "0" else "1")
    console.cookies.set(COOKIE, forged)
    assert console.get("/console/", follow_redirects=False).status_code == 303


def test_expired_cookie_redirects(console: TestClient) -> None:
    console.cookies.set(COOKIE, sign_session(ACTOR.id, int(time.time()) - 1, b"s" * 32))
    assert console.get("/console/", follow_redirects=False).status_code == 303


def test_revoked_key_ends_console_session(console: TestClient, admins: Admins) -> None:
    login(console)
    assert console.get("/console/").status_code == 200
    admins.active.clear()  # the admin key was revoked
    assert console.get("/console/", follow_redirects=False).status_code == 303


def test_session_round_trip() -> None:
    value = sign_session(ACTOR.id, 2_000, b"k" * 32)
    assert read_session(value, b"k" * 32, now=1_999) == ACTOR.id
    assert read_session(value, b"k" * 32, now=2_000) is None
    assert read_session(value, b"x" * 32, now=1_000) is None
    assert read_session("garbage", b"k" * 32, now=1_000) is None


def test_security_headers_on_every_console_response(console: TestClient) -> None:
    responses = [
        console.get("/console/login"),
        console.get("/console/", follow_redirects=False),
        login(console),
        console.get("/console/"),
        console.get("/console/static/htmx.min.js"),
    ]
    for response in responses:
        assert response.headers["content-security-policy"] == (
            "default-src 'self'; frame-ancestors 'none'"
        )
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "same-origin"


def test_console_escapes_names(console: TestClient) -> None:
    login(console)
    for path in ("/console/", "/console/tenants/acme"):
        text = console.get(path).text
        assert EVIL not in text and "&lt;script&gt;" in text


def test_usage_fragment_polls(console: TestClient) -> None:
    login(console)
    page = console.get("/console/tenants/acme/usage").text
    assert 'hx-get="/console/tenants/acme/usage/live"' in page and 'hx-trigger="every 10s"' in page
    fragment = console.get("/console/tenants/acme/usage/live")
    assert (
        fragment.status_code == 200 and "<html" not in fragment.text and "0.054000" in fragment.text
    )


def test_no_raw_keys_or_bodies_on_pages(console: TestClient) -> None:
    login(console)
    for path, _ in PAGES:
        text = console.get(path).text
        assert TENANT_KEY not in text and ADMIN not in text
        assert "a" * 64 not in text  # hashes shortened


def test_logout_clears_cookie(console: TestClient) -> None:
    login(console)
    response = console.post("/console/logout", follow_redirects=False)
    assert response.status_code == 303 and 'doorway_console=""' in response.headers["set-cookie"]


def test_cross_origin_login_refused(console: TestClient) -> None:
    response = login(console, Origin="https://evil.example")
    assert response.status_code == 403 and "set-cookie" not in response.headers


def test_static_assets_served_with_licences(console: TestClient) -> None:
    for name in (
        "htmx.min.js",
        "pico.classless.min.css",
        "licenses/htmx-LICENSE.txt",
        "licenses/pico-LICENSE.md",
    ):
        assert console.get(f"/console/static/{name}").status_code == 200


def test_console_not_in_openapi(console: TestClient) -> None:
    assert not any(p.startswith("/console") for p in console.get("/openapi.json").json()["paths"])


def test_audit_verify_fragment(console: TestClient) -> None:
    login(console)
    response = console.get("/console/tenants/acme/audit/verify")
    assert response.status_code == 200 and "OK" in response.text and "2 rows" in response.text
