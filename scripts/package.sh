#!/usr/bin/env bash
# Package the complete engine folder into a single portable tarball.
# The result can be moved to any VM/PaaS and run without rebuilding
# anything from scratch:  tar -xzf <tarball> && docker compose up --build
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"
NAME="$(basename "$ROOT")"
OUT="${1:-$ROOT/../$NAME.tar.gz}"

# Refresh the manifest so the bundle always describes itself.
{
  echo "# $NAME — portable bundle manifest"
  echo "# packaged: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  find . -type f \
    -not -path './.git/*' -not -path './data/*' \
    -not -name '__pycache__' -not -path '*/__pycache__/*' \
    -not -name '*.pyc' -not -name '.env' \
    | sort
} > MANIFEST.txt

tar -czf "$OUT" \
  --exclude='.git' --exclude='data' --exclude='__pycache__' \
  --exclude='*.pyc' --exclude='.env' \
  -C "$ROOT/.." "$NAME"

echo "Packaged: $OUT"
ls -lh "$OUT"
