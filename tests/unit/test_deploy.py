"""The observability stack's configs, and the demo agent's trace context (one trace per ticket)."""

import importlib.util
import re
from pathlib import Path
from types import ModuleType

import yaml

REPO = Path.cwd()


def load(path: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(Path(path).stem, REPO / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_agent_sends_one_traceparent_per_ticket() -> None:
    tracing = load("demo/trace_context.py")
    ticket = tracing.Ticket()
    first, second = ticket.headers(), ticket.headers()
    pattern = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-01")
    a, b = pattern.fullmatch(first["traceparent"]), pattern.fullmatch(second["traceparent"])
    assert a and b
    assert a[1] == b[1] == ticket.trace_id  # the same trace for every call of the ticket
    assert a[1] != "0" * 32
    assert tracing.Ticket().trace_id != ticket.trace_id  # a new ticket, a new trace


def test_deploy_configs_parse() -> None:
    prometheus = yaml.safe_load((REPO / "deploy/prometheus/prometheus.yml").read_text())
    targets = [
        target
        for job in prometheus["scrape_configs"]
        for static in job["static_configs"]
        for target in static["targets"]
    ]
    assert targets == ["gateway:9464"]
    tempo = yaml.safe_load((REPO / "deploy/tempo/tempo.yaml").read_text())
    assert tempo["server"]["http_listen_port"] == 3200
    sources = yaml.safe_load(
        (REPO / "deploy/grafana/provisioning/datasources/datasources.yaml").read_text()
    )
    assert {(s["uid"], s["type"]) for s in sources["datasources"]} == {
        ("prometheus", "prometheus"),
        ("tempo", "tempo"),
    }


def test_images_are_pinned() -> None:
    for name in ("prometheus", "tempo", "grafana"):
        first = (REPO / f"deploy/{name}/Dockerfile").read_text().splitlines()[0]
        assert re.fullmatch(r"FROM [a-z/]+:v?\d+\.\d+\.\d+", first), first


def test_admin_tour_script_syntax() -> None:
    import shutil
    import subprocess

    script = REPO / "demo" / "admin-tour.sh"
    assert script.stat().st_mode & 0o111  # executable
    bash = shutil.which("bash")
    assert bash is not None
    subprocess.run([bash, "-n", str(script)], check=True)  # noqa: S603 - our own script, parse only


def test_gif_script_syntax_and_tools(tmp_path: Path) -> None:
    import shutil
    import subprocess

    bash = shutil.which("bash")
    assert bash is not None
    for name in ("record-gif.sh", "demo.cast.sh"):
        script = REPO / "demo" / name
        assert script.stat().st_mode & 0o111, name
        subprocess.run([bash, "-n", str(script)], check=True)  # noqa: S603 - parse only
    result = subprocess.run(  # noqa: S603 - our own script, with an empty tools dir
        [bash, str(REPO / "demo" / "record-gif.sh")],
        cwd=REPO,
        env={"PATH": "/usr/bin:/bin", "TOOLS_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2 and "make tools" in result.stderr
