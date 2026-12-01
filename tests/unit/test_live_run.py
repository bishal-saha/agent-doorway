"""`make live-run`: opt-in, capped by the gateway's own budget, and never prints the key."""

from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from tests_live_stub import run_live
from typer.testing import CliRunner

from agent_doorway.cli.main import app
from agent_doorway.metering.prices import load_prices
from agent_doorway.policy.model import parse_policy

REPO = Path.cwd()
SCRIPT = REPO / "demo" / "live-run.sh"
FAKE_KEY = "sk-ant-api03-FAKEKEYFORTESTS0000000000"


def run(tmp_path: Path, env: dict[str, str], policy: Path | None = None) -> Any:
    """The shared stubbed runner; with no ANTHROPIC_API_KEY in ``env``, the key is left out."""
    key = env.pop("ANTHROPIC_API_KEY", None)
    return run_live(tmp_path, env, policy, key=key)


def test_live_run_refuses_without_key(tmp_path: Path) -> None:
    result = run(tmp_path, {})
    assert result.returncode == 2
    assert "ANTHROPIC_API_KEY" in result.stderr
    assert not (tmp_path / "calls.log").exists()  # nothing was called


def test_live_run_refuses_without_budget(tmp_path: Path) -> None:
    policy = yaml.safe_load((REPO / "policies" / "live.yaml").read_text())
    del policy["teams"]["agent"]["budget"]
    unbudgeted = tmp_path / "live.yaml"
    unbudgeted.write_text(yaml.safe_dump(policy))
    result = run(tmp_path, {"ANTHROPIC_API_KEY": FAKE_KEY}, unbudgeted)
    assert result.returncode == 2 and "budget" in result.stderr
    assert not (tmp_path / "calls.log").exists()


def test_live_run_never_echoes_key(tmp_path: Path) -> None:
    result = run(tmp_path, {"ANTHROPIC_API_KEY": FAKE_KEY})
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls.log").read_text()
    assert FAKE_KEY not in calls
    assert FAKE_KEY not in result.stdout + result.stderr
    written = list((tmp_path / "results").glob("live-run-*.md"))
    assert len(written) == 1
    report = written[0].read_text()
    assert FAKE_KEY not in report
    for value in ("claude-test-model", "demo/live-run.sh", "USD 10", "$0.001000"):
        assert value in report


def test_prices_cheapest_picks_flat_priced_claude_model() -> None:
    table = load_prices(None)
    flat = {
        name: price.input_per_mtok + price.output_per_mtok
        for name, price in table.models.items()
        if name.startswith("claude-") and not any(c in name for c in "*?[")
    }
    expected = min(sorted(flat), key=lambda name: flat[name])
    result = CliRunner().invoke(app, ["prices", "cheapest", "--provider", "anthropic"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == expected


def test_live_policy_is_valid_and_capped() -> None:
    policy = parse_policy((REPO / "policies" / "live.yaml").read_text(), "live.yaml")
    budget = policy.teams["agent"].budget
    assert budget is not None and budget.monthly_usd == Decimal("10")
    assert policy.models == ("claude-*",)
