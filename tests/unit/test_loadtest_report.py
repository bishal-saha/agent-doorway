"""loadtest/report.py: k6's summary → a Markdown section, refusing runs that measured refusals."""

import copy
import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO = Path.cwd()
SUMMARY: dict[str, Any] = json.loads((REPO / "tests/fixtures/k6-summary.json").read_text())
META = {
    "cpu": "Example CPU 8-Core",
    "cores": 8,
    "memory_gb": 16,
    "os": "Linux 6.0",
    "docker": "29.0.0",
    "commit": "0123456789ab",
    "date": "2026-12-01",
    "k6": "k6 v1.8.3",
    "vus": 10,
    "duration_s": 30,
}


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("report", REPO / "loadtest" / "report.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


report = load()


def test_summary_table_per_scenario() -> None:
    text = report.summarize(SUMMARY, META)
    rows = {line.split("|")[1].strip(): line for line in text.splitlines() if line.startswith("| ")}
    assert "| json " in rows["json"] and "10.0" in rows["json"] and "20.0" in rows["json"]
    assert "30.0" in rows["json"]  # p99
    assert "10.0/s" in rows["json"]  # 300 requests over 30 s
    assert "| 0 |" in rows["mcp"]  # errors
    for value in (
        "Example CPU 8-Core",
        "8 cores",
        "16 GB",
        "0123456789ab",
        "k6 v1.8.3",
        "10 virtual users",
    ):
        assert value in text


def test_report_refuses_runs_with_errors() -> None:
    failed = copy.deepcopy(SUMMARY)
    failed["metrics"]["json_errors"] = {"count": 3, "rate": 0.1}
    with pytest.raises(report.RefuseToReport, match="json: 3 errors"):
        report.summarize(failed, META)


def test_report_refuses_missing_scenario() -> None:
    partial = copy.deepcopy(SUMMARY)
    del partial["metrics"]["mcp_latency"]
    with pytest.raises(report.RefuseToReport, match="mcp"):
        report.summarize(partial, META)


@pytest.mark.parametrize("field", sorted(META))
def test_report_refuses_missing_metadata(field: str) -> None:
    meta = {k: v for k, v in META.items() if k != field}
    with pytest.raises(report.RefuseToReport, match=field):
        report.summarize(SUMMARY, meta)


def test_write_replaces_only_the_results_block(tmp_path: Path) -> None:
    doc = tmp_path / "benchmarks.md"
    doc.write_text(
        "# Bench\n\nMethod.\n\n<!-- results:start -->\nold\n<!-- results:end -->\n\nAfter.\n"
    )
    report.write_results(doc, "NEW TABLE")
    text = doc.read_text()
    assert "NEW TABLE" in text and "old" not in text
    assert text.startswith("# Bench\n\nMethod.") and text.rstrip().endswith("After.")


def test_benchmarks_doc_has_no_hand_written_results() -> None:
    text = (REPO / "docs" / "benchmarks.md").read_text()
    block = text.split("<!-- results:start -->")[1].split("<!-- results:end -->")[0]
    assert report.results_block_ok(block)  # the placeholder, or report.py's own output


def test_loadtest_policy_never_refuses_but_runs_the_checks() -> None:
    policy = yaml.safe_load((REPO / "policies" / "loadtest.yaml").read_text())
    assert min(policy["rate_limits"].values()) >= 1_000_000  # on (Redis work measured), never hit
    assert policy["models"] == ["mock"]
