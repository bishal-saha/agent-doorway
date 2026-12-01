"""Admin commands: `doorway db`, `doorway tenants`, `doorway teams`, `doorway keys`.

They are thin: parse arguments, open a transaction, call the admin service, print the result.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated

import typer
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.admin import service
from agent_doorway.audit.log import AuditUnavailable
from agent_doorway.cli.common import load_settings_or_exit
from agent_doorway.config import Settings
from agent_doorway.db.engine import make_engine, make_sessionmaker
from agent_doorway.db.migrate import upgrade

db_app = typer.Typer(help="Database schema.", no_args_is_help=True)
tenants_app = typer.Typer(help="Tenants (customers or business units).", no_args_is_help=True)
teams_app = typer.Typer(help="Teams inside a tenant.", no_args_is_help=True)
keys_app = typer.Typer(help="API keys (one team each).", no_args_is_help=True)


@asynccontextmanager
async def session_scope(settings: Settings) -> AsyncIterator[AsyncSession]:
    """One transaction: committed if the command succeeds, rolled back if it raises."""
    engine = make_engine(settings.database_url)
    try:
        async with make_sessionmaker(engine).begin() as session:
            yield session
    finally:
        await engine.dispose()


def database_error(exc: Exception) -> typer.Exit:
    # Only the exception type: database error text can include the connection string.
    typer.echo(
        f"Error: database error ({type(exc).__name__}). Is Postgres reachable, and has "
        "`doorway db upgrade` been run?",
        err=True,
    )
    return typer.Exit(code=1)


def run[T](work: Callable[[AsyncSession], Awaitable[T]]) -> T:
    settings = load_settings_or_exit()

    async def main() -> T:
        async with session_scope(settings) as session:
            return await work(session)

    try:
        return asyncio.run(main())
    except AuditUnavailable:
        typer.echo(
            "Error: the audit log can't be written right now, so the change was not made.",
            err=True,
        )
        raise typer.Exit(code=1) from None
    except (service.AdminError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    except (SQLAlchemyError, OSError) as exc:
        raise database_error(exc) from None


@db_app.command("upgrade")
def db_upgrade() -> None:
    """Apply all pending database migrations."""
    settings = load_settings_or_exit()
    try:
        asyncio.run(upgrade(settings.database_url))
    except (SQLAlchemyError, OSError) as exc:
        raise database_error(exc) from None
    typer.echo("Database is up to date.")


@tenants_app.command("create")
def tenants_create(
    slug: Annotated[str, typer.Argument(help="Short id, e.g. acme.")],
    name: Annotated[str, typer.Option(help="Display name.")],
) -> None:
    """Create a tenant."""
    tenant = run(lambda s: service.create_tenant(s, slug, name))
    typer.echo(f"Created tenant {tenant.slug} ({tenant.name}).")


@teams_app.command("create")
def teams_create(
    tenant: Annotated[str, typer.Argument(help="Tenant slug.")],
    slug: Annotated[str, typer.Argument(help="Team slug, e.g. support.")],
) -> None:
    """Create a team inside a tenant."""
    team = run(lambda s: service.create_team(s, tenant, slug))
    typer.echo(f"Created team {team.tenant_slug}/{team.slug}.")


@keys_app.command("create")
def keys_create(
    tenant: Annotated[str, typer.Argument(help="Tenant slug.")],
    team: Annotated[str, typer.Argument(help="Team slug.")],
    name: Annotated[str, typer.Option(help="What the key is for, e.g. support-bot.")],
) -> None:
    """Create an API key. The key is printed once, on stdout; messages go to stderr."""
    key = run(lambda s: service.create_key(s, tenant, team, name))
    typer.echo(f"Created key {key.prefix} for {key.tenant_slug}/{key.team_slug}.", err=True)
    typer.echo("Store it now: it is shown only once and cannot be recovered.", err=True)
    typer.echo(key.raw)


@keys_app.command("list")
def keys_list(tenant: Annotated[str, typer.Argument(help="Tenant slug.")]) -> None:
    """List a tenant's keys (prefixes only; the keys themselves are never stored)."""
    keys = run(lambda s: service.list_keys(s, tenant))
    typer.echo(f"{'PREFIX':<13}{'TEAM':<20}{'STATUS':<9}{'CREATED':<12}NAME")
    for k in keys:
        status = "revoked" if k.revoked_at else "active"
        created = k.created_at.date().isoformat()
        typer.echo(f"{k.prefix:<13}{k.team_slug:<20}{status:<9}{created:<12}{k.name}")


@keys_app.command("revoke")
def keys_revoke(
    prefix: Annotated[str, typer.Argument(help="Key prefix, e.g. dw_1a2b3c4d.")],
) -> None:
    """Revoke a key. It stops working on the next request."""
    run(lambda s: service.revoke_key(s, prefix))
    typer.echo(f"Revoked key {prefix}.")
