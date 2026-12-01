#!/usr/bin/env bash
# What the demo GIF shows (`make gif` records it): a stack already up, then two scenarios, each
# with the command typed out first. About a minute. Needs the Compose stack running.
set -euo pipefail

say() { printf '\n\033[1m$ %s\033[0m\n' "$1"; sleep 1; }

say "curl -s localhost:8080/readyz"
curl -s localhost:8080/readyz
echo
sleep 1
say "make demo-5   # a team reaches its monthly budget: a warning, then a 402"
./demo/scenario-5-budget.sh | sed -n '1,8p'  # sed reads it all: head would cut the pipe (pipefail)
sleep 2
say "make demo-6   # an edited row, then a rewritten chain: the audit log catches both"
./demo/scenario-6-tamper.sh | grep -E '^==|PROBLEM|OK$|TAMPERED'
sleep 3
