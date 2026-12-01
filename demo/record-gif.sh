#!/usr/bin/env bash
# `make gif`: record demo/demo.cast.sh with asciinema and turn it into a GIF with agg.
#
#   make gif                     # -> results/demo.gif (a draft, not committed)
#   make gif PUBLISH=1           # -> docs/demo.gif (the README's demo; record it on the public repo)
#
# Needs `make tools` (asciinema, agg) and the Compose stack running (docker compose up -d --wait).
set -euo pipefail

TOOLS_DIR=${TOOLS_DIR:-.tools/bin}
for tool in asciinema agg; do
  [ -x "$TOOLS_DIR/$tool" ] || { echo "$tool not found in $TOOLS_DIR: run make tools first" >&2; exit 2; }
done
curl -sf "${GATEWAY_URL:-http://localhost:8080}/readyz" >/dev/null || {
  echo "The gateway is not up. Start it: docker compose up -d --build --wait" >&2
  exit 2
}
OUT=${OUT:-results/demo.gif}
[ "${PUBLISH:-}" = "1" ] && OUT=docs/demo.gif
mkdir -p "$(dirname "$OUT")" results
CAST=results/demo.cast
"$TOOLS_DIR/asciinema" rec --headless --overwrite --window-size 110x32 \
  --command "bash demo/demo.cast.sh" "$CAST"
"$TOOLS_DIR/agg" --speed 1.2 "$CAST" "$OUT"
echo "Written to $OUT."
