#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

exec python3 -u "$DIR/app.py" \
  --host "${NUMDECK_HOST:-127.0.0.1}" \
  --port "${NUMDECK_PORT:-8765}" \
  --db "${NUMDECK_DB:-$DIR/numdeck.sqlite3}" \
  "$@"
