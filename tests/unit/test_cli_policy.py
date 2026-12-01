"""`doorway policy check`, and the demo policies shipped in policies/."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_doorway.cli.main import app
from agent_doorway.policy.model import Policy, parse_policy

runner = CliRunner()
# The repo being tested: tests run from its root (make check, and tools/verify-step, which runs
# a copy of these tests from a temporary folder against another repo).
REPO = Path.cwd()


def test_check_ok(tmp_path: Path) -> None:
    policy = tmp_path / "acme.yaml"
    policy.write_text("guardrails:\n  level: strict\n")
    result = runner.invoke(app, ["policy", "check", str(policy)])
    assert result.exit_code == 0
    assert result.output == f"ok {policy}\n"


def test_check_reports_error_exit_1(tmp_path: Path) -> None:
    policy = tmp_path / "acme.yaml"
    policy.write_text("guardrail:\n  level: strict\n")
    result = runner.invoke(app, ["policy", "check", str(policy)])
    assert result.exit_code == 1
    assert result.output.startswith(f"error {policy}: acme.yaml: guardrail:")


def test_check_multiple_files(tmp_path: Path) -> None:
    good, bad = tmp_path / "good.yaml", tmp_path / "bad.yaml"
    good.write_text("version: 1\n")
    bad.write_text("models: [mock\n")
    result = runner.invoke(app, ["policy", "check", str(good), str(bad)])
    assert result.exit_code == 1  # any bad file fails the run, but every file is reported
    assert f"ok {good}\n" in result.output
    assert f"error {bad}: bad.yaml: not valid YAML" in result.output


def test_check_missing_file(tmp_path: Path) -> None:
    result = runner.invoke(app, ["policy", "check", str(tmp_path / "nope.yaml")])
    assert result.exit_code == 1
    assert "cannot read" in result.output


def test_check_needs_a_file() -> None:
    assert runner.invoke(app, ["policy", "check"]).exit_code != 0


@pytest.mark.parametrize(
    "name",
    [
        "_default.yaml",
        "kestrel.yaml",
        "kestrel-strict.yaml",
        "kestrel-redacted.yaml",
        "kestrel-full.yaml",
    ],
)
def test_demo_policies_are_valid(name: str) -> None:
    path = REPO / "policies" / name
    parse_policy(path.read_text(), name)


def test_demo_policies_differ_where_the_demo_needs_it() -> None:
    def load(name: str) -> Policy:
        return parse_policy((REPO / "policies" / name).read_text(), name)

    standard, strict = load("kestrel.yaml"), load("kestrel-strict.yaml")
    assert standard.guardrails.level == "standard"
    assert strict.guardrails.level == "strict"
    assert standard.pii.redact and strict.pii.redact


def test_demo_budgeted_team() -> None:
    # Scenario 5: one mock call costs $0.018 at the demo prices, so calls 1-2 pass, call 3 warns
    # (72 %) and call 4 is refused. Must match demo/scenario-5-budget.sh.
    from decimal import Decimal

    from agent_doorway.policy.model import Budget

    policy = parse_policy((REPO / "policies" / "kestrel.yaml").read_text(), "kestrel.yaml")
    team = policy.teams["budgeted"]
    assert team.budget == Budget(monthly_usd=Decimal("0.05"), warn_at=Decimal("0.5"))
    assert team.models == ("mock",)


def test_demo_capture_levels_differ() -> None:
    def level(name: str) -> str:
        return parse_policy((REPO / "policies" / name).read_text(), name).bodies.capture

    assert [level(f"{n}.yaml") for n in ("kestrel", "kestrel-redacted", "kestrel-full")] == [
        "off",
        "redacted",
        "full",
    ]


def test_apply_calls_the_service_layer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager
    from typing import Any

    from agent_doorway.admin import policies
    from agent_doorway.cli import admin
    from agent_doorway.config import Settings, get_settings

    @asynccontextmanager
    async def scope(_: Settings) -> AsyncIterator[Any]:
        yield object()

    seen: dict[str, Any] = {}

    async def apply_policy(
        _: Any, policy_dir: Any, tenant: str, text: str, actor: Any, now: Any
    ) -> str:
        seen.update(dir=policy_dir, tenant=tenant, text=text, actor=actor.prefix)
        return "e" * 64

    monkeypatch.setattr(admin, "session_scope", scope)
    monkeypatch.setattr(policies, "apply_policy", apply_policy)
    monkeypatch.setenv("DOORWAY_POLICY_DIR", str(tmp_path))
    get_settings.cache_clear()
    source = tmp_path / "new.yaml"
    source.write_text("version: 1\n")
    try:
        result = runner.invoke(app, ["policy", "apply", "acme", str(source)])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0, result.output
    assert "Applied policy for tenant acme (sha256 eeeeeeeeeeee)." in result.stdout
    assert seen == {"dir": tmp_path, "tenant": "acme", "text": "version: 1\n", "actor": "cli"}
