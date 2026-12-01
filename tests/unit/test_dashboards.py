"""The two Grafana dashboards: they use only metrics the gateway really exposes, they use all of
them (no fake metrics, no unwatched ones), and the scenario scripts' panel links exist."""

import json
import re
from pathlib import Path
from typing import Any

from agent_doorway.telemetry.metrics import Metrics

REPO = Path.cwd()
DASHBOARDS = REPO / "deploy" / "grafana" / "dashboards"
UIDS = {"ops.json": "doorway-ops", "spend-and-safety.json": "doorway-spend-safety"}
NAME = re.compile(r"\bdoorway_[a-z_]+")
SUFFIXES = ("_total", "_bucket", "_count", "_sum")


def load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((DASHBOARDS / name).read_text())
    return data


def families(expr: str) -> set[str]:
    found = set()
    for name in NAME.findall(expr):
        for suffix in SUFFIXES:
            if name.endswith(suffix):
                name = name.removesuffix(suffix)
                break
        found.add(name)
    return found


def prometheus_exprs(dashboard: dict[str, Any]) -> list[str]:
    return [
        target["expr"]
        for panel in dashboard["panels"]
        if panel["datasource"]["uid"] == "prometheus"
        for target in panel["targets"]
    ]


def test_dashboards_reference_only_real_metrics() -> None:
    used: set[str] = set()
    for name in UIDS:
        for expr in prometheus_exprs(load(name)):
            used |= families(expr)
    assert used <= set(Metrics.ATTRIBUTES), used - set(Metrics.ATTRIBUTES)  # nothing made up
    assert set(Metrics.ATTRIBUTES) <= used, set(Metrics.ATTRIBUTES) - used  # nothing unwatched


def test_dashboard_uids_and_panel_ids_stable() -> None:
    for name, uid in UIDS.items():
        dashboard = load(name)
        assert dashboard["uid"] == uid
        ids = [panel["id"] for panel in dashboard["panels"]]
        assert len(ids) == len(set(ids)) and all(isinstance(i, int) for i in ids)
        assert all(panel["title"] for panel in dashboard["panels"])
    assert load("ops.json")["title"] == "Ops"
    assert load("spend-and-safety.json")["title"] == "Spend & Safety"


def test_ops_has_a_tempo_traces_panel() -> None:
    tempo = [p for p in load("ops.json")["panels"] if p["datasource"]["uid"] == "tempo"]
    assert len(tempo) == 1


def test_scenario_panel_links_exist() -> None:
    panels = {uid: {p["id"] for p in load(name)["panels"]} for name, uid in UIDS.items()}
    links = []
    for script in (REPO / "demo").glob("*.sh"):
        links += re.findall(r"/d/([a-z-]+)\?viewPanel=(\d+)", script.read_text())
    assert links, "the scenario scripts point at no panel"
    for uid, panel in links:
        assert int(panel) in panels[uid], (uid, panel)
