"""`doorway bodies`: look at and erase captured prompt and response text (ADR 0009).

Only tenants whose policy captures bodies have any. Purging deletes text, never audit rows, and is
itself recorded in the tenant's chain (``bodies.purged``, with the filter and the count), in the
same transaction as the delete.
"""

from datetime import UTC, datetime
from typing import Annotated

import typer
from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.audit import bodies, queries
from agent_doorway.audit.bodies import CapturedBody
from agent_doorway.cli.admin import run

bodies_app = typer.Typer(help="Captured prompt and response text.", no_args_is_help=True)

Tenant = Annotated[str, typer.Option(help="Tenant slug.")]


@bodies_app.command("show")
def show(
    tenant: Tenant,
    task_id: Annotated[str, typer.Option(help="The task whose bodies to show.")],
) -> None:
    """Print the captured request and response text of one task."""

    async def work(session: AsyncSession) -> list[CapturedBody]:
        found = await queries.tenant_id(session, tenant)
        return await bodies.show_in_session(session, found, task_id)

    found = run(work)
    if not found:
        typer.echo(f"No captured bodies for task {task_id!r} in tenant {tenant}.")
        return
    for body in found:
        typer.echo(
            f"== call {body.call_id} {body.part} ({body.level}, sha256 {body.sha256[:12]}, "
            f"expires {body.expires_at.astimezone(UTC):%Y-%m-%d})"
        )
        typer.echo(body.content)


@bodies_app.command("purge")
def purge(
    tenant: Tenant,
    task_id: Annotated[str | None, typer.Option(help="Only this task's bodies.")] = None,
    before: Annotated[
        datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Only bodies captured before this UTC day."),
    ] = None,
) -> None:
    """Delete captured bodies now (erasure on request), and record the purge in the audit log."""

    async def work(session: AsyncSession) -> int:
        found = await queries.tenant_id(session, tenant)
        day = before.date() if before is not None else None
        return await bodies.purge_in_session(session, found, task_id, day, datetime.now(UTC))

    count = run(work)
    noun = "body" if count == 1 else "bodies"
    typer.echo(f"Purged {count} captured {noun} for tenant {tenant}.")
