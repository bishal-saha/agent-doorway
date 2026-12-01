"""`doorway audit`: prove a tenant's audit log is intact, sign its head, and look at it.

``verify`` exits 1 when the chain or a checkpoint shows tampering, 0 otherwise. Calls with a start
row and no end row are warnings (exit 0) unless ``--strict``. Rows are shown with short hashes and
metadata only: the log never holds prompt or response text.
"""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.audit import queries
from agent_doorway.audit.chain import AuditRow, ChainReport, ChainVerifier, Problem
from agent_doorway.audit.checkpoint import (
    Checkpoint,
    check_against_checkpoints,
    generate_keypair,
    load_public_key,
    load_signing_key,
    public_path,
    read_checkpoints,
    write_checkpoint,
)
from agent_doorway.cli.admin import run
from agent_doorway.cli.common import load_settings_or_exit
from agent_doorway.metering.prices import usd

audit_app = typer.Typer(help="The audit log: verify, checkpoint, show.", no_args_is_help=True)

Tenant = Annotated[str, typer.Option(help="Tenant slug.")]
NO_CHECKPOINTS = (
    "WARNING: no signed checkpoints found: a full rewrite can't be detected without checkpoints "
    "(set DOORWAY_AUDIT_SIGNING_KEY_FILE and DOORWAY_CHECKPOINT_DIR)."
)


def _fail(message: str) -> typer.Exit:
    typer.echo(f"Error: {message}", err=True)
    return typer.Exit(code=1)


@audit_app.command("keygen")
def keygen(
    path: Annotated[Path, typer.Argument(help="Where to write the private key (PEM).")],
    if_missing: Annotated[bool, typer.Option(help="Do nothing if the key already exists.")] = False,
) -> None:
    """Create the Ed25519 key that signs checkpoints (and its public half, PATH.pub)."""
    if path.exists():
        if if_missing:
            typer.echo(f"Signing key {path} already exists; kept.")
            return
        raise _fail(f"{path} already exists. A signing key is never overwritten.")
    typer.echo(f"Signing key written to {path} (key id {generate_keypair(path)}).")


@audit_app.command("checkpoint")
def checkpoint(tenant: Tenant) -> None:
    """Sign the tenant's chain head now (the gateway also does this on a timer)."""
    settings = load_settings_or_exit()
    key_file, directory = settings.audit_signing_key_file, settings.checkpoint_dir
    if key_file is None or directory is None:
        raise _fail("set DOORWAY_AUDIT_SIGNING_KEY_FILE and DOORWAY_CHECKPOINT_DIR first.")
    key = load_signing_key(key_file)

    async def work(session: AsyncSession) -> tuple[int, Checkpoint | None]:
        found = await queries.tenant_id(session, tenant)
        seq, head = await queries.head(session, found)
        return seq, write_checkpoint(directory, key, found, seq, head, datetime.now(UTC))

    seq, written = run(work)
    if written is None:
        typer.echo(f"Nothing new to sign for tenant {tenant} (head seq {seq}).")
    else:
        typer.echo(f"Checkpoint for tenant {tenant} signed at seq {written.seq}.")


def _public_key_file() -> Path | None:
    settings = load_settings_or_exit()
    if settings.audit_public_key_file is not None:
        return settings.audit_public_key_file
    if settings.audit_signing_key_file is not None:
        return public_path(settings.audit_signing_key_file)
    return None


@audit_app.command("verify")
def verify(
    tenant: Tenant,
    grace: Annotated[
        int, typer.Option(help="Seconds before a call with no end row is reported.")
    ] = 3600,
    strict: Annotated[bool, typer.Option(help="Unfinished calls fail too.")] = False,
) -> None:
    """Check the tenant's hash chain, and that it matches every signed checkpoint."""
    settings = load_settings_or_exit()
    directory = settings.checkpoint_dir
    key_file = _public_key_file()

    async def work(
        session: AsyncSession,
    ) -> tuple[uuid.UUID, ChainReport, dict[int, str], list[Checkpoint]]:
        found = await queries.tenant_id(session, tenant)
        # Read once, before the rows: the gateway may sign a newer head while they stream, and a
        # checkpoint read afterwards would have no row hash to compare with (a false alarm).
        checkpoints = read_checkpoints(directory, found) if directory is not None else []
        wanted = {c.seq for c in checkpoints}
        verifier, hashes_at = ChainVerifier(), {}
        async for row in queries.tenant_rows(session, found):
            verifier.add(row)
            if row.seq in wanted:
                hashes_at[row.seq] = row.row_hash
        report = verifier.finish(now=datetime.now(UTC), grace=timedelta(seconds=grace))
        return found, report, hashes_at, checkpoints

    found, report, hashes_at, checkpoints = run(work)
    typer.echo(f"Chain for tenant {tenant}: {report.rows} rows, head seq {report.head_seq}.")
    problems: list[Problem] = list(report.problems)
    if checkpoints and key_file is not None and key_file.exists():
        problems += check_against_checkpoints(
            found, report, hashes_at, checkpoints, load_public_key(key_file)
        )
        typer.echo(f"Checkpoints: {len(checkpoints)}, latest at seq {checkpoints[-1].seq}.")
    elif checkpoints:
        count = len(checkpoints)
        noun = "checkpoint was" if count == 1 else "checkpoints were"
        typer.echo(
            f"WARNING: {count} {noun} NOT checked: no public key (set "
            "DOORWAY_AUDIT_PUBLIC_KEY_FILE), so a full rewrite can't be detected.",
            err=True,
        )
    else:
        typer.echo(NO_CHECKPOINTS, err=True)
    for problem in sorted(problems, key=lambda p: p.seq):
        typer.echo(f"PROBLEM seq {problem.seq}: {problem.kind} ({problem.detail})")
    if report.unfinished:
        count = len(report.unfinished)
        calls = "call started" if count == 1 else "calls started"
        verb = "has" if count == 1 else "have"
        typer.echo(
            f"WARNING: {count} {calls} more than {grace} s ago {verb} no end row "
            f"(the answer may have gone out unrecorded): "
            + ", ".join(str(call) for call in report.unfinished),
            err=True,
        )
    failed = bool(problems) or (strict and bool(report.unfinished))
    typer.echo("TAMPERED" if problems else ("UNFINISHED" if failed else "OK"))
    if failed:
        raise typer.Exit(code=1)


def _cell(value: object) -> str:
    return "-" if value in (None, (), "") else str(value)


def _cells(row: AuditRow) -> tuple[str, ...]:
    cost = usd(row.cost_micros) if row.cost_micros is not None else "-"
    tokens = f"{row.input_tokens}/{row.output_tokens}" if row.input_tokens is not None else "-"
    return (
        str(row.seq),
        f"{row.created_at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
        row.event,
        _cell(row.task_id),
        _cell(row.model or row.tool),
        _cell(row.action),
        _cell(row.status_code),
        tokens,
        cost,
        _cell(",".join(row.rules)),
        (row.response_sha256 or row.prompt_sha256 or "-")[:12],
    )


HEADER: tuple[str, ...] = (
    "SEQ",
    "TIME",
    "EVENT",
    "TASK",
    "MODEL/TOOL",
    "ACTION",
    "HTTP",
    "TOKENS",
    "COST_USD",
    "RULES",
    "SHA256",
)
RIGHT = {0, 6, 7, 8}  # numbers line up on the right


def _table(rows: list[AuditRow]) -> list[str]:
    """Columns as wide as their widest cell, so long task ids keep the table straight."""
    table = [HEADER, *(_cells(row) for row in rows)]
    widths = [max(len(line[i]) for line in table) for i in range(len(HEADER))]
    return [
        "  ".join(
            cell.rjust(widths[i]) if i in RIGHT else cell.ljust(widths[i])
            for i, cell in enumerate(line)
        ).rstrip()
        for line in table
    ]


@audit_app.command("show")
def show(
    tenant: Tenant,
    last: Annotated[int, typer.Option(min=1, help="How many rows, newest last.")] = 20,
    task_id: Annotated[str | None, typer.Option(help="Only rows of this task.")] = None,
) -> None:
    """The tenant's latest audit rows: metadata and short hashes, never text."""

    async def work(session: AsyncSession) -> list[AuditRow]:
        found = await queries.tenant_id(session, tenant)
        rows: list[AuditRow] = []
        async for row in queries.tenant_rows(session, found, task_id):
            rows.append(row)
            del rows[:-last]
        return rows

    for line in _table(run(work)):
        typer.echo(line)
