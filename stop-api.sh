#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PY="$ROOT/.venv/bin/python"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3 || true)"
fi
if [[ -z "$PY" ]]; then
  echo "ERROR: python3 not found" >&2
  exit 1
fi

PORT="$("$PY" - "$ROOT" <<'PYEOF'
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
port = 8080
for name in ("ai-mode.config.json", "config.json", ".ai-mode.json"):
    path = root / name
    if path.is_file():
        try:
            value = json.loads(path.read_text(encoding="utf-8-sig")).get("port")
            if value not in (None, ""):
                port = int(value)
        except Exception:
            pass
        break
print(port)
PYEOF
)"

if ! command -v lsof >/dev/null 2>&1; then
  echo "ERROR: lsof is required to locate the listener on port $PORT" >&2
  exit 1
fi

PIDS="$(lsof -nP -tiTCP:"$PORT" -sTCP:LISTEN || true)"
if [[ -z "$PIDS" ]]; then
  echo "No listener on port $PORT"
  exit 0
fi
echo "Stopping listener on port $PORT: $PIDS"
# shellcheck disable=SC2086
kill $PIDS
