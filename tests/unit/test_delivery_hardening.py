"""Phase 9 review fixes: a live run that works and checks what the gateway enforces, a load test
that can't publish a failing stack or skip real work, a kind smoke that fails on failures, and a
chart that can run real providers."""

import importlib.util
import re
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO = Path.cwd()
HELM = REPO / ".tools" / "bin" / "helm"
CHART = REPO / "deploy" / "helm" / "agent-doorway"


def agent(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    for name in ("DOORWAY_SUPPORT_KEY", "DOORWAY_FINANCE_KEY", "KESTREL_ORDER"):
        monkeypatch.setenv(name, "x")
    monkeypatch.syspath_prepend(str(REPO / "demo"))
    spec = importlib.util.spec_from_file_location(
        "kestrel_agent", REPO / "demo" / "kestrel_agent.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_live_servers_are_in_the_live_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    servers = set(agent(monkeypatch).LIVE_SERVERS)
    policy = yaml.safe_load((REPO / "policies" / "live.yaml").read_text())
    assert servers and servers <= set(policy["mcp_servers"])


def test_live_run_applies_the_policy_and_refuses_a_mismatch(tmp_path: Path) -> None:
    from tests_live_stub import run_live

    ok = run_live(tmp_path / "ok", {})
    assert ok.returncode == 0, ok.stderr
    calls = (tmp_path / "ok" / "calls.log").read_text().splitlines()
    first_apply = next(i for i, c in enumerate(calls) if "policy apply live" in c)
    first_key = next(i for i, c in enumerate(calls) if "keys create" in c)
    assert first_apply < first_key  # the budget is in the gateway before any key or call
    bad = run_live(tmp_path / "bad", {"STUB_MISMATCH": "1"})
    assert bad.returncode == 2 and "differs" in bad.stderr


def test_loadtest_exercises_rate_limits_and_budget() -> None:
    policy = yaml.safe_load((REPO / "policies" / "loadtest.yaml").read_text())
    assert (
        policy["rate_limits"]["key_per_minute"] > 0
        and policy["rate_limits"]["tenant_per_minute"] > 0
    )
    assert policy["teams"]["bench"]["budget"]["monthly_usd"] > 0


def test_loadtest_validates_bodies_not_just_status() -> None:
    script = (REPO / "loadtest" / "gateway.js").read_text()
    assert "data: [DONE]" in script and '"error"' in script  # stream: complete, no in-band error
    assert "choices" in script  # json: an answer
    assert "lookup" in script  # mcp: real tools, not an empty list from a failing upstream
    assert 'gracefulStop: "0s"' in script


def test_benchmarks_check_accepts_report_output() -> None:
    import importlib

    spec = importlib.util.spec_from_file_location("report", REPO / "loadtest" / "report.py")
    assert spec is not None and spec.loader is not None
    report: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    assert report.results_block_ok("Not run yet. Run `make loadtest PUBLISH=1` ...\n")
    section = report.summarize(
        {
            "metrics": {
                f"{n}_latency": {"med": 1.0, "p(95)": 2.0, "p(99)": 3.0, "count": 10}
                for n in ("json", "stream", "mcp")
            }
        },
        {k: 1 for k in report.META_FIELDS} | {"date": "2026-12-01", "commit": "abc", "k6": "k6 v1"},
    )
    assert report.results_block_ok(section)
    assert not report.results_block_ok("| json | 1 | 99.0/s | 1 | 1 | 1 | 0 |\n")  # typed by hand


def test_kind_smoke_fails_on_bad_status() -> None:
    script = (REPO / "deploy" / "kind" / "smoke.sh").read_text()
    assert re.search(r'\[ "\$\w+" = 200 \] \|\|', script)
    assert "exec deploy/" in script  # never a pod picked by label (the migrate pod matched)


def helm(*args: str) -> str:
    out = subprocess.run([str(HELM), *args], capture_output=True, text=True, check=False)  # noqa: S603
    assert out.returncode == 0, out.stderr
    return out.stdout


def rendered(*sets: str) -> list[dict[str, Any]]:
    args = ["template", "doorway", str(CHART)]
    for value in sets:
        args += ["--set", value]
    return [d for d in yaml.safe_load_all(helm(*args)) if d]


@pytest.mark.tools
def test_migration_pods_never_match_the_service() -> None:
    docs = rendered()
    service = next(d for d in docs if d["kind"] == "Service")
    job = next(d for d in docs if d["kind"] == "Job")
    labels = job["spec"]["template"]["metadata"]["labels"]
    assert not all(labels.get(k) == v for k, v in service["spec"]["selector"].items())


@pytest.mark.tools
def test_chart_can_run_real_providers() -> None:
    docs = rendered(
        "mock.enabled=false",
        "extraEnv[0].name=DOORWAY_MODEL_ROUTES",
        "extraEnv[0].value=routes-json",
    )
    deployment = next(d for d in docs if d["kind"] == "Deployment")
    env = {e["name"]: e for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    for name, key in (
        ("ANTHROPIC_API_KEY", "anthropic-api-key"),
        ("OPENAI_API_KEY", "openai-api-key"),
    ):
        ref = env[name]["valueFrom"]["secretKeyRef"]
        assert ref["key"] == key and ref["optional"] is True
    assert env["DOORWAY_MOCK_PROVIDER_ENABLED"]["value"] == "false"
    assert env["DOORWAY_MODEL_ROUTES"]["value"] == "routes-json"


def test_chart_readme_ships_the_public_key() -> None:
    assert "audit.pem.pub" in (CHART / "README.md").read_text()


def test_docs_cite_the_tests_that_prove_them() -> None:
    threat = (REPO / "docs" / "threat-model.md").read_text()
    assert "test_pii_redacted_before_provider" in threat
    assert "test_team_hits_budget_warn_then_402_both_shapes" in threat
    assert "test_dials_the_checked_ip_not_the_name" in threat
    arch = (REPO / "docs" / "architecture.md").read_text()
    assert arch.index("**Metering**") < arch.index("**Output checks**")
