"""`make live-run`: opt-in, capped by the gateway's own budget, and never prints the key."""

import os
import subprocess
from decimal import Decimal
from pathlib import Path

import yaml
from typer.testing import CliRunner

from agent_doorway.cli.main import app
from agent_doorway.metering.prices import load_prices
from agent_doorway.policy.model import parse_policy

REPO = Path.cwd()
SCRIPT = REPO / "demo" / "live-run.sh"
FAKE_KEY = "sk-ant-api03-FAKEKEYFORTESTS0000000000"

STUB = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$*" in
  *"keys create"*) echo "dw_00000000_" ;;
  *"prices cheapest"*) echo "claude-test-model" ;;
  *"usage task"*) echo "Task live-x (tenant live)"; echo "  cost:    \\$0.001000" ;;
esac
exit 0
"""


def run(
    tmp_path: Path, env: dict[str, str], policy: Path | None = None
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("docker", "uv"):
        stub = bin_dir / name
        stub.write_text(STUB)
        stub.chmod(0o755)
    full = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_LOG": str(tmp_path / "calls.log"),
        "RESULTS_DIR": str(tmp_path / "results"),
        "ENV_FILE": str(tmp_path / "no.env"),
        "LIVE_POLICY": str(policy or REPO / "policies" / "live.yaml"),
        **env,
    }
    return subprocess.run(  # noqa: S603 - our own script, with stubs
        ["/usr/bin/env", "bash", str(SCRIPT)],
        cwd=REPO,
        env=full,
        capture_output=True,
        text=True,
        check=False,
    )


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
