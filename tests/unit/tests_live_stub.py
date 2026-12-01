"""Runs demo/live-run.sh with stub `docker` and `uv` on PATH (shared by the live-run tests)."""

import os
import subprocess
from pathlib import Path

REPO = Path.cwd()
FAKE_KEY = "sk-ant-api03-FAKEKEYFORTESTS0000000000"
STUB = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$*" in
  *"policy apply"*) cat > /dev/null; echo "Applied policy for tenant live (sha256 x)." ;;
  *"cat /etc/doorway/policies/live.yaml"*)
    if [ -n "${STUB_MISMATCH:-}" ]; then echo "version: 1"; else cat "$LIVE_POLICY"; fi ;;
  *"keys create"*) echo "dw_00000000_" ;;
  *"prices cheapest"*) echo "claude-test-model" ;;
  *"usage task"*) echo "Task live-x (tenant live)"; echo "  cost:    \\$0.001000" ;;
esac
exit 0
"""


def run_live(
    work: Path, env: dict[str, str], policy: Path | None = None, key: str | None = FAKE_KEY
) -> subprocess.CompletedProcess[str]:
    bin_dir = work / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("docker", "uv"):
        stub = bin_dir / name
        stub.write_text(STUB)
        stub.chmod(0o755)
    full = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_LOG": str(work / "calls.log"),
        "RESULTS_DIR": str(work / "results"),
        "ENV_FILE": str(work / "no.env"),
        "LIVE_POLICY": str(policy or REPO / "policies" / "live.yaml"),
        "LIVE_RELOAD_WAIT": "0",
        **({"ANTHROPIC_API_KEY": key} if key else {}),
        **env,
    }
    return subprocess.run(  # noqa: S603 - our own script, with stubs
        ["/usr/bin/env", "bash", str(REPO / "demo" / "live-run.sh")],
        cwd=REPO,
        env=full,
        capture_output=True,
        text=True,
        check=False,
    )
