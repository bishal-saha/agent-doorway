"""The Helm chart, rendered with the pinned helm: lint-clean, no secret values anywhere, a hardened
pod, migrations as a pre-install hook. Plus: every GitHub Action pinned by commit SHA."""

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path.cwd()
CHART = REPO / "deploy" / "helm" / "agent-doorway"
HELM = REPO / ".tools" / "bin" / "helm"
MARKER = "zebra-umbrella-7731"


def helm(*args: str) -> str:
    result = subprocess.run(  # noqa: S603 - the pinned helm on our own chart
        [str(HELM), *args], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def render(*sets: str) -> list[dict[str, Any]]:
    args = ["template", "doorway", str(CHART)]
    for value in sets:
        args += ["--set", value]
    return [doc for doc in yaml.safe_load_all(helm(*args)) if doc]


def kind(docs: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [d for d in docs if d["kind"] == name]


tools = pytest.mark.tools


@tools
def test_chart_lints() -> None:
    helm("lint", "--strict", str(CHART))


@tools
def test_chart_renders_no_secret_values() -> None:
    docs = render(
        f"existingSecret={MARKER}-secret-name",
        f"auditSigning.existingSecret={MARKER}-signing",
        f"otel.endpoint=http://{MARKER}-tempo:4318",
    )
    for doc in docs:
        if doc["kind"] in ("ConfigMap", "Secret"):
            assert MARKER not in yaml.safe_dump(doc), doc["kind"]
    (deployment,) = kind(docs, "Deployment")
    env = {e["name"]: e for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    for name in ("DOORWAY_DATABASE_URL", "DOORWAY_REDIS_URL", "DOORWAY_CONSOLE_SECRET"):
        assert "value" not in env[name], name
        assert env[name]["valueFrom"]["secretKeyRef"]["name"] == f"{MARKER}-secret-name"
    assert kind(docs, "Secret") == []  # the chart never creates a Secret


@tools
def test_pod_security_context() -> None:
    (deployment,) = kind(render(), "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == 10001
    container = pod["containers"][0]["securityContext"]
    assert container["readOnlyRootFilesystem"] is True
    assert container["allowPrivilegeEscalation"] is False
    assert container["capabilities"]["drop"] == ["ALL"]


@tools
def test_migration_job_is_a_pre_install_hook() -> None:
    (job,) = kind(render(), "Job")
    hooks = job["metadata"]["annotations"]["helm.sh/hook"]
    assert set(hooks.split(",")) == {"pre-install", "pre-upgrade"}
    assert job["spec"]["template"]["spec"]["containers"][0]["args"] == ["db", "upgrade"]


@tools
def test_probes_point_at_health_endpoints() -> None:
    (deployment,) = kind(render(), "Deployment")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"


@tools
def test_metrics_port_off_by_default() -> None:
    (deployment,) = kind(render(), "Deployment")
    env = {
        e["name"]: e.get("value")
        for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env["DOORWAY_METRICS_PORT"] == "0"
    (on,) = kind(render("metrics.enabled=true"), "Deployment")
    env_on = {
        e["name"]: e.get("value") for e in on["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env_on["DOORWAY_METRICS_PORT"] == "9464"


def test_workflow_actions_pinned_by_sha() -> None:
    for workflow in (REPO / ".github" / "workflows").glob("*.yml"):
        for line in workflow.read_text().splitlines():
            if "uses:" in line:
                assert re.search(r"uses: [\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d", line), (
                    workflow.name,
                    line,
                )
