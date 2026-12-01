"""`doorway policy check`: validate policy files before deploying them.

The gateway also checks every file at startup and on each reload, but finding a typo in CI or
before a commit is cheaper than finding it in a log line.
"""

import uuid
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


@policy_app.command("apply")
def apply(
    tenant: Annotated[str, typer.Argument(help="Tenant slug.")],
    file: Annotated[Path, typer.Argument(help="The policy file to apply.")],
) -> None:
    """Validate a policy, record it in the tenant's audit chain, and make it the tenant's policy
    (in DOORWAY_POLICY_DIR; the gateway reloads it)."""
    from datetime import UTC, datetime

    from agent_doorway.admin import policies
    from agent_doorway.admin.admin_keys import AdminPrincipal
    from agent_doorway.cli.admin import run
    from agent_doorway.cli.common import load_settings_or_exit

    settings = load_settings_or_exit()
    text = file.read_text()
    actor = AdminPrincipal(id=uuid.UUID(int=0), prefix="cli", name="doorway CLI")
    digest = run(
        lambda s: policies.apply_policy(
            s, settings.policy_dir, tenant, text, actor, datetime.now(UTC)
        )
    )
    typer.echo(f"Applied policy for tenant {tenant} (sha256 {digest[:12]}).")
