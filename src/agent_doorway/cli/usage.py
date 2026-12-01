"""`doorway usage`: what tenants, teams, models and tasks have spent."""

from datetime import datetime
from typing import Annotated

import typer
from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.admin.service import NotFound
from agent_doorway.cli.admin import run
from agent_doorway.metering import report
from agent_doorway.metering.prices import usd
from agent_doorway.metering.report import GroupBy, UsageRow

usage_app = typer.Typer(help="Usage and cost (USD).", no_args_is_help=True)

Day = Annotated[datetime | None, typer.Option(formats=["%Y-%m-%d"], help="UTC day, inclusive.")]
COLUMNS = ("CALLS", "INCOMPLETE", "INPUT", "OUTPUT", "UNPRICED", "COST_USD")


def _line(key: str, row: UsageRow, width: int) -> str:
    numbers = (row.calls, row.incomplete, row.input_tokens, row.output_tokens, row.unpriced_calls)
    cells = "".join(f"{n:>12}" for n in numbers)
    return f"{key:<{width}}{cells}{usd(row.cost_micros):>14}"


@usage_app.command("report")
def usage_report(
    tenant: Annotated[str, typer.Option(help="Tenant slug.")],
    team: Annotated[str | None, typer.Option(help="Only this team.")] = None,
    since: Day = None,
    until: Day = None,
    by: Annotated[GroupBy, typer.Option(help="One row per team, model or task.")] = "team",
) -> None:
    """Calls, tokens and cost, one row per team, model or task, with a total."""
    rows = run(
        lambda s: report.usage_report(
            s,
            tenant,
            team=team,
            since=since.date() if since else None,
            until=until.date() if until else None,
            by=by,
        )
    )
    width = max([len(r.key) for r in rows] + [len(by), 5]) + 2
    header = "".join(f"{c:>12}" for c in COLUMNS[:-1]) + f"{COLUMNS[-1]:>14}"
    typer.echo(f"{by.upper():<{width}}{header}")
    for row in rows:
        typer.echo(_line(row.key, row, width))
    total = UsageRow(
        key="TOTAL",
        calls=sum(r.calls for r in rows),
        incomplete=sum(r.incomplete for r in rows),
        input_tokens=sum(r.input_tokens for r in rows),
        output_tokens=sum(r.output_tokens for r in rows),
        cost_micros=sum(r.cost_micros for r in rows),
        unpriced_calls=sum(r.unpriced_calls for r in rows),
    )
    typer.echo(_line("TOTAL", total, width))


@usage_app.command("task")
def usage_task(
    task_id: Annotated[str, typer.Argument(help="The X-Task-Id the calls were sent with.")],
    tenant: Annotated[str, typer.Option(help="Tenant slug.")],
) -> None:
    """What one task cost: every call sent with that X-Task-Id."""

    async def work(session: AsyncSession) -> UsageRow:
        row = await report.task_cost(session, tenant, task_id)
        if row is None:
            raise NotFound(f"No usage recorded for task {task_id!r} in tenant {tenant}.")
        return row

    row = run(work)
    typer.echo(f"Task {task_id} (tenant {tenant})")
    typer.echo(f"  calls:   {row.calls} ({row.incomplete} incomplete)")
    typer.echo(f"  tokens:  {row.input_tokens} in, {row.output_tokens} out")
    typer.echo(f"  cost:    ${usd(row.cost_micros)}")
    typer.echo(f"  models:  {', '.join(row.models)}")
    if row.unpriced_calls:
        calls = "call has" if row.unpriced_calls == 1 else "calls have"
        typer.echo(f"  note:    {row.unpriced_calls} {calls} no price (not in the cost)")
