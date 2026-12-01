"""`doorway policy check`: validate policy files before deploying them.

The gateway also checks every file at startup and on each reload, but finding a typo in CI or
before a commit is cheaper than finding it in a log line.
"""

from pathlib import Path
from typing import Annotated

import typer

from agent_doorway.policy.model import PolicyError, parse_policy

policy_app = typer.Typer(help="Tenant policies (YAML).", no_args_is_help=True)


@policy_app.command("check")
def check(
    files: Annotated[list[Path], typer.Argument(help="Policy files to validate.")],
) -> None:
    """Validate each file. Prints `ok` or `error` per file; exits 1 if any file is invalid."""
    failed = False
    for path in files:
        try:
            parse_policy(path.read_text(), path.name)
        except OSError as exc:
            typer.echo(f"error {path}: cannot read ({type(exc).__name__})")
            failed = True
        except PolicyError as exc:
            typer.echo(f"error {path}: {exc}")
            failed = True
        else:
            typer.echo(f"ok {path}")
    if failed:
        raise typer.Exit(1)
