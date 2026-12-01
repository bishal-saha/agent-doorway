#!/usr/bin/env python3
"""Turn k6's --summary-export JSON into the results section of docs/benchmarks.md.

    python3 loadtest/report.py meta --vus 10 --duration-s 30 --k6 .tools/bin/k6 > results/meta.json
    python3 loadtest/report.py report results/k6-summary.json results/meta.json [--write FILE]

It refuses to report a run with any errors (a latency measured through 4xx/5xx answers is not the
gateway's overhead), a missing scenario, or missing metadata (a number without its hardware,
versions and commit can't be checked). Stdlib only. Published numbers come from the public repo.
"""

import argparse
import json
import os
import platform
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCENARIOS = ("json", "stream", "mcp")
META_FIELDS = (
    "cpu",
    "cores",
    "memory_gb",
    "os",
    "docker",
    "commit",
    "date",
    "k6",
    "vus",
    "duration_s",
)
START, END = "<!-- results:start -->", "<!-- results:end -->"


class RefuseToReport(Exception):
    pass


def summarize(summary: dict[str, Any], meta: dict[str, Any]) -> str:
    missing = [field for field in META_FIELDS if meta.get(field) in (None, "")]
    if missing:
        raise RefuseToReport("missing metadata: " + ", ".join(missing))
    metrics = summary.get("metrics", {})
    problems = []
    for name in SCENARIOS:
        if f"{name}_latency" not in metrics:
            problems.append(f"{name}: no requests recorded")
        errors = int(metrics.get(f"{name}_errors", {}).get("count", 0))
        if errors:
            problems.append(f"{name}: {errors} errors")
    if problems:
        raise RefuseToReport("; ".join(problems))
    duration = float(meta["duration_s"])
    lines = [
        f"Run on {meta['date']} at commit `{meta['commit']}` with {meta['k6']}: "
        f"{meta['vus']} virtual users, {meta['duration_s']} s per scenario, mock provider.",
        f"Hardware: {meta['cpu']}, {meta['cores']} cores, {meta['memory_gb']} GB; "
        f"{meta['os']}; Docker {meta['docker']}.",
        "",
        "| Scenario | Requests | Throughput | p50 (ms) | p95 (ms) | p99 (ms) | Errors |",
        "|---|---|---|---|---|---|---|",
    ]
    for name in SCENARIOS:
        m = metrics[f"{name}_latency"]
        count = int(m["count"])
        lines.append(
            f"| {name} | {count} | {count / duration:.1f}/s | {m['med']:.1f} | "
            f"{m['p(95)']:.1f} | {m['p(99)']:.1f} | 0 |"
        )
    return "\n".join(lines) + "\n"


HEADER = re.compile(r"Run on \d{4}-\d{2}-\d{2} at commit `[^`]+` with k6 ")
TABLE = "| Scenario | Requests | Throughput | p50 (ms) | p95 (ms) | p99 (ms) | Errors |"


def results_block_ok(block: str) -> bool:
    """The placeholder, or a section written by summarize() (never a table typed by hand)."""
    if block.strip().startswith("Not run yet") and "|" not in block:
        return True
    return HEADER.match(block.strip()) is not None and TABLE in block


def write_results(doc: Path, section: str) -> None:
    text = doc.read_text()
    head, rest = text.split(START, 1)
    _, tail = rest.split(END, 1)
    doc.write_text(f"{head}{START}\n{section}{END}{tail}")


def _run(*command: str) -> str:
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()  # noqa: S603


def collect_meta(vus: int, duration_s: int, k6: str) -> dict[str, Any]:
    cpu = ""
    for line in Path("/proc/cpuinfo").read_text().splitlines():
        if line.startswith("model name"):
            cpu = line.split(":", 1)[1].strip()
            break
    memory_kb = next(
        int(line.split()[1])
        for line in Path("/proc/meminfo").read_text().splitlines()
        if line.startswith("MemTotal")
    )
    return {
        "cpu": cpu,
        "cores": os.cpu_count(),
        "memory_gb": round(memory_kb / 1024 / 1024),
        "os": f"{platform.system()} {platform.release()}",
        "docker": _run("docker", "version", "--format", "{{.Server.Version}}"),
        "commit": _run("git", "rev-parse", "--short=12", "HEAD"),
        "date": datetime.now(UTC).strftime("%Y-%m-%d"),
        "k6": _run(k6, "version").split(" (")[0],
        "vus": vus,
        "duration_s": duration_s,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    meta = commands.add_parser("meta")
    meta.add_argument("--vus", type=int, required=True)
    meta.add_argument("--duration-s", type=int, required=True)
    meta.add_argument("--k6", required=True)
    rep = commands.add_parser("report")
    rep.add_argument("summary", type=Path)
    rep.add_argument("meta", type=Path)
    rep.add_argument("--write", type=Path)
    args = parser.parse_args()
    if args.command == "meta":
        print(json.dumps(collect_meta(args.vus, args.duration_s, args.k6), indent=2))
        return 0
    try:
        section = summarize(json.loads(args.summary.read_text()), json.loads(args.meta.read_text()))
    except RefuseToReport as error:
        print(f"Not reported: {error}", file=sys.stderr)
        return 1
    print(section)
    if args.write is not None:
        write_results(args.write, section)
        print(f"Written to {args.write}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
