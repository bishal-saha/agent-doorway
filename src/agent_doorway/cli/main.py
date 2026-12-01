"""`doorway` CLI entry point."""

from typing import Annotated

import typer
import uvicorn

from agent_doorway import __version__
from agent_doorway.cli import admin
from agent_doorway.cli.admin_keys import admin_keys_app
from agent_doorway.cli.audit import audit_app
from agent_doorway.cli.bodies import bodies_app
from agent_doorway.cli.common import load_settings_or_exit
from agent_doorway.cli.policy import policy_app
from agent_doorway.cli.prices import prices_app
from agent_doorway.cli.usage import usage_app

app = typer.Typer(help="Agent Doorway: a control plane for company AI.", no_args_is_help=True)
app.add_typer(admin.db_app, name="db")
app.add_typer(admin.tenants_app, name="tenants")
app.add_typer(admin.teams_app, name="teams")
app.add_typer(admin.keys_app, name="keys")
app.add_typer(policy_app, name="policy")
app.add_typer(usage_app, name="usage")
app.add_typer(audit_app, name="audit")
app.add_typer(bodies_app, name="bodies")
app.add_typer(admin_keys_app, name="admin-keys")
app.add_typer(prices_app, name="prices")


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"agent-doorway {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option("--version", callback=_print_version, is_eager=True, help="Show the version."),
    ] = False,
) -> None:
    """Agent Doorway command-line interface."""


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Interface to bind.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8080,
    reload: Annotated[bool, typer.Option(help="Restart on code changes (dev only).")] = False,
) -> None:
    """Run the gateway HTTP server."""
    # Validate the configuration before uvicorn starts, so a mistake is reported in a few clear
    # lines instead of a long traceback.
    load_settings_or_exit()
    uvicorn.run(
        "agent_doorway.api.app:create_app",
        factory=True,
        host=host,
        port=port,
        reload=reload,
    )
