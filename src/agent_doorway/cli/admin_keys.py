"""`doorway admin-keys`: keys for the admin API and console (ADR 0011).

Only the CLI can make them: it has database access, so it bootstraps the first one.
"""

from typing import Annotated

import typer

from agent_doorway.admin import admin_keys
from agent_doorway.cli.admin import run

admin_keys_app = typer.Typer(help="Admin keys (admin API and console).", no_args_is_help=True)


@admin_keys_app.command("create")
def create(name: Annotated[str, typer.Argument(help="What this key is for.")]) -> None:
    """Create an admin key. It is printed once, on stdout."""
    key = run(lambda s: admin_keys.create_admin_key(s, name))
    typer.echo(f"Created admin key {key.prefix} ({key.name}).", err=True)
    typer.echo("Store it now: it is shown only once and cannot be recovered.", err=True)
    typer.echo(key.raw)


@admin_keys_app.command("list")
def list_keys() -> None:
    """Admin keys: prefix, name, created, revoked."""
    for key in run(admin_keys.list_admin_keys):
        revoked = f"revoked {key.revoked_at:%Y-%m-%d}" if key.revoked_at else "active"
        typer.echo(f"{key.prefix}  {key.name:<24}  {key.created_at:%Y-%m-%d}  {revoked}")


@admin_keys_app.command("revoke")
def revoke(prefix: Annotated[str, typer.Argument(help="The key's prefix, dwa_xxxxxxxx.")]) -> None:
    """Revoke an admin key: the API refuses it and its console sessions end."""
    run(lambda s: admin_keys.revoke_admin_key(s, prefix))
    typer.echo(f"Revoked admin key {prefix}.")
