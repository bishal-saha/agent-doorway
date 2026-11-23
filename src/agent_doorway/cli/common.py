"""Helpers shared by CLI commands."""

import typer
from pydantic import ValidationError

from agent_doorway.config import Settings, get_settings


def load_settings_or_exit() -> Settings:
    """Load the configuration, or print the problems in a few clear lines and exit with code 2.

    Only field names and messages are printed, never the input values: they can hold passwords.
    """
    try:
        return get_settings()
    except ValidationError as exc:
        typer.echo("Invalid configuration:", err=True)
        for error in exc.errors():
            field = "DOORWAY_" + "_".join(str(part) for part in error["loc"]).upper()
            typer.echo(f"  {field}: {error['msg']}", err=True)
        raise typer.Exit(code=2) from None
