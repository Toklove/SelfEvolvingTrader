#!/usr/bin/env bash
# ---------------------------------------------------------------
# Self-Evolving Trader - Cross-platform launcher (Linux / macOS)
# Usage: ./start_trader.sh [--check] [--no-browser] [--host H] [--port P]
# ---------------------------------------------------------------
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

HOST="${TRADER_HOST:-127.0.0.1}"
PORT="${TRADER_PORT:-8777}"
CHECK_ONLY=0
OPEN_BROWSER=1
DEMO_FLAG=()

usage() {
  cat <<'EOF'
Usage: ./start_trader.sh [options]

Options:
  --demo         Start in offline zero-API-key demo mode (synthetic data + sample cards)
  --check        Check Python version and dependencies without starting the server
  --no-browser   Do not automatically open the browser
  --host HOST    Bind address (default: 127.0.0.1 or $TRADER_HOST)
  --port PORT    Bind port (default: 8777 or $TRADER_PORT)
  -h, --help     Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --demo) DEMO_FLAG=(--demo); shift ;;
    --check) CHECK_ONLY=1; shift ;;
    --no-browser) OPEN_BROWSER=0; shift ;;
    --host) HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[WARN] Unknown option: $1" >&2; shift ;;
  esac
done

find_python() {
  if [[ -x ".venv/bin/python" ]]; then
    echo ".venv/bin/python"; return 0
  fi
  if [[ -x "venv/bin/python" ]]; then
    echo "venv/bin/python"; return 0
  fi
  for cand in python3 python; do
    if command -v "$cand" >/dev/null 2>&1; then
      echo "$cand"; return 0
    fi
  done
  return 1
}

PY="$(find_python || true)"
if [[ -z "$PY" ]]; then
  echo "[ERROR] Python 3.10+ not found in PATH or .venv/." >&2
  exit 1
fi

"$PY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' || {
  echo "[ERROR] Python 3.10+ is required (found $("$PY" --version 2>&1))." >&2
  exit 1
}

echo "============================================================"
echo " Self-Evolving Trader"
echo " Project : $SCRIPT_DIR"
echo " Python  : $PY ($("$PY" --version 2>&1))"
echo " URL     : http://${HOST}:${PORT}/"
echo "============================================================"

MISSING="$("$PY" - <<'PYEOF'
import importlib.util
pkgs = [
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("pandas", "pandas"),
    ("numpy", "numpy"),
    ("pyarrow", "pyarrow"),
    ("httpx", "httpx"),
    ("websocket", "websocket-client"),
]
missing = [pkg for mod, pkg in pkgs if importlib.util.find_spec(mod) is None]
print(" ".join(missing))
PYEOF
)"

if [[ -n "$MISSING" ]]; then
  echo "[WARN] Missing packages: $MISSING"
  if [[ "$CHECK_ONLY" -eq 1 ]]; then
    echo "[HINT] Run: $PY -m pip install -r requirements.txt"
    exit 1
  fi
  echo "[INFO] Installing dependencies from requirements.txt..."
  "$PY" -m pip install -r requirements.txt
else
  echo "[OK] All required packages are installed."
fi

if [[ "$CHECK_ONLY" -eq 1 ]]; then
  echo "[OK] Environment check passed."
  exit 0
fi

if [[ "$OPEN_BROWSER" -eq 1 ]]; then
  URL="http://${HOST}:${PORT}/"
  (
    sleep 2
    if command -v xdg-open >/dev/null 2>&1; then
      xdg-open "$URL" >/dev/null 2>&1 || true
    elif command -v open >/dev/null 2>&1; then
      open "$URL" >/dev/null 2>&1 || true
    fi
  ) &
fi

exec "$PY" -m web.server --host "$HOST" --port "$PORT" "${DEMO_FLAG[@]}"
