"""`doorway prices`: what the price table says (the live run picks its model here)."""

from typing import Annotated, Literal

import typer

from agent_doorway.cli.common import load_settings_or_exit
from agent_doorway.metering.prices import load_prices

prices_app = typer.Typer(help="The model price table.", no_args_is_help=True)
PREFIXES = {"anthropic": "claude-"}


@prices_app.command("cheapest")
def cheapest(
    provider: Annotated[Literal["anthropic"], typer.Option(help="Provider.")] = "anthropic",
) -> None:
    """The provider's cheapest model (input + output price per million tokens), exact names only;
    ties broken by name."""
    table = load_prices(load_settings_or_exit().prices_file)
    candidates = {
        name: price.input_per_mtok + price.output_per_mtok
        for name, price in table.models.items()
        if name.startswith(PREFIXES[provider]) and not any(c in name for c in "*?[")
    }
    if not candidates:
        typer.echo(f"Error: the price table has no {provider} model.", err=True)
        raise typer.Exit(code=1)
    typer.echo(min(sorted(candidates), key=lambda name: candidates[name]))
