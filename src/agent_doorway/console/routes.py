"""Console pages. Each page calls the same service functions as the admin API and the CLI; the
console itself changes nothing (only login and logout are POSTs), so actions stay in the API and
the CLI (ADR 0011). Templates autoescape; hashes are shortened; no key or body text is shown."""

import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.admin import service, views
from agent_doorway.admin.admin_keys import AdminPrincipal
from agent_doorway.audit import queries
from agent_doorway.audit import verify as verify_module
from agent_doorway.audit.chain import AuditRow
from agent_doorway.console.session import COOKIE, LIFETIME_SECONDS, read_session, sign_session
from agent_doorway.metering import report
from agent_doorway.metering.prices import usd
from agent_doorway.metering.spend import month_key

router = APIRouter(prefix="/console", include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.filters["usd"] = usd
templates.env.filters["short"] = lambda value: (value or "")[:12] or "-"
LOGIN = "/console/login"
INVALID = "Invalid admin key."


def _secret(request: Request) -> bytes:
    secret: bytes = request.app.state.console_secret
    return secret


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    return origin is None or urlsplit(origin).netloc == request.headers.get("host")


async def require_console_admin(request: Request) -> AdminPrincipal:
    value = request.cookies.get(COOKIE, "")
    admin_id = read_session(value, _secret(request), int(time.time())) if value else None
    admin = await request.app.state.admin_authenticator.by_id(admin_id) if admin_id else None
    if admin is None:
        raise HTTPException(status_code=303, headers={"Location": LOGIN})
    return admin  # type: ignore[no-any-return]


Admin = Annotated[AdminPrincipal, Depends(require_console_admin)]


async def read[T](request: Request, work: Callable[[AsyncSession], Awaitable[T]]) -> T:
    try:
        async with request.app.state.sessions() as session:
            return await work(session)
    except service.NotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None


def page(request: Request, name: str, admin: AdminPrincipal | None, **context: Any) -> HTMLResponse:
    return templates.TemplateResponse(request, name, {"admin": admin, **context})


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request) -> HTMLResponse:
    return page(request, "login.html", None, error=None)


@router.post("/login", response_model=None)
async def login(request: Request) -> Response:
    if not _same_origin(request):
        return Response("Cross-origin login refused.", status_code=403)
    form = parse_qs((await request.body()).decode("utf-8", errors="replace"))
    raw = (form.get("key") or [""])[0].strip()
    admin = await request.app.state.admin_authenticator.authenticate(raw) if raw else None
    if admin is None:
        response = page(request, "login.html", None, error=INVALID)
        response.status_code = 401
        return response
    expires = int(time.time()) + LIFETIME_SECONDS
    redirect = RedirectResponse("/console/", status_code=303)
    redirect.set_cookie(
        COOKIE,
        sign_session(admin.id, expires, _secret(request)),
        max_age=LIFETIME_SECONDS,
        path="/console",
        httponly=True,
        samesite="strict",
        secure=request.app.state.settings.console_secure_cookie,
    )
    return redirect


@router.post("/logout", response_model=None)
async def logout(request: Request) -> Response:
    if not _same_origin(request):
        return Response("Cross-origin logout refused.", status_code=403)
    redirect = RedirectResponse(LOGIN, status_code=303)
    redirect.delete_cookie(COOKIE, path="/console")
    return redirect


@router.get("/", response_class=HTMLResponse)
async def tenants(request: Request, admin: Admin) -> HTMLResponse:
    found = await read(request, service.list_tenants)
    return page(request, "tenants.html", admin, tenants=found)


@router.get("/tenants/{tenant}", response_class=HTMLResponse)
async def tenant(request: Request, admin: Admin, tenant: str) -> HTMLResponse:
    async def work(session: AsyncSession) -> tuple[Any, Any]:
        return await service.list_teams(session, tenant), await service.list_keys(session, tenant)

    teams, keys = await read(request, work)
    return page(request, "tenant.html", admin, tenant=tenant, teams=teams, keys=keys)


def _month_start() -> Any:
    return datetime.now(UTC).date().replace(day=1)


async def _usage(request: Request, tenant: str) -> Any:
    return await read(
        request,
        lambda s: report.usage_report(s, tenant, since=_month_start(), by="team"),
    )


@router.get("/tenants/{tenant}/usage", response_class=HTMLResponse)
async def usage(request: Request, admin: Admin, tenant: str) -> HTMLResponse:
    rows = await _usage(request, tenant)
    return page(request, "usage.html", admin, tenant=tenant, rows=rows)


@router.get("/tenants/{tenant}/usage/live", response_class=HTMLResponse)
async def usage_live(request: Request, admin: Admin, tenant: str) -> HTMLResponse:
    rows = await _usage(request, tenant)
    return page(request, "usage_fragment.html", admin, tenant=tenant, rows=rows)


@router.get("/tenants/{tenant}/budgets", response_class=HTMLResponse)
async def budgets(request: Request, admin: Admin, tenant: str) -> HTMLResponse:
    month = month_key(datetime.now(UTC))
    rows = await read(
        request, lambda s: views.budgets(s, request.app.state.policies, tenant, month)
    )
    return page(request, "budgets.html", admin, tenant=tenant, rows=rows, month=month)


@router.get("/tenants/{tenant}/blocks", response_class=HTMLResponse)
async def blocks(request: Request, admin: Admin, tenant: str) -> HTMLResponse:
    rows = await read(request, lambda s: views.recent_blocks(s, tenant, 50))
    return page(request, "blocks.html", admin, tenant=tenant, rows=rows)


@router.get("/tenants/{tenant}/audit", response_class=HTMLResponse)
async def audit(request: Request, admin: Admin, tenant: str) -> HTMLResponse:
    async def work(session: AsyncSession) -> list[AuditRow]:
        found: uuid.UUID = await queries.tenant_id(session, tenant)
        rows: list[AuditRow] = []
        async for row in queries.tenant_rows(session, found):
            rows.append(row)
            del rows[:-50]
        return list(reversed(rows))

    rows = await read(request, work)
    return page(request, "audit.html", admin, tenant=tenant, rows=rows)


@router.get("/tenants/{tenant}/audit/verify", response_class=HTMLResponse)
async def audit_verify(request: Request, admin: Admin, tenant: str) -> HTMLResponse:
    settings = request.app.state.settings
    result = await read(
        request,
        lambda s: verify_module.verify_tenant(
            s,
            tenant,
            checkpoint_dir=settings.checkpoint_dir,
            public_key=verify_module.public_key_file(settings),
            grace=timedelta(hours=1),
            now=datetime.now(UTC),
        ),
    )
    return page(request, "verify_fragment.html", admin, tenant=tenant, result=result)
