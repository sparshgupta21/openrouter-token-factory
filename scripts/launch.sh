#!/usr/bin/env bash
set -euo pipefail

SETUP_VSCODE=false
PORT=8787

for arg in "$@"; do
  case "$arg" in
    --setup-vscode) SETUP_VSCODE=true ;;
    --port=*) PORT="${arg#--port=}" ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

echo "=== OpenRouter Token Factory (ortf) Launcher ==="

if [ ! -x ".venv/bin/python" ]; then
  echo "[1/4] Creating Python virtual environment (.venv)..."
  python3 -m venv .venv
fi

echo "[2/4] Installing / updating ortf..."
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -e .

ORTF_CFG="${ORTF_HOME:-$HOME/.ortf}/config.yaml"
if [ ! -f "$ORTF_CFG" ]; then
  echo "[3/4] Running first-time ortf init..."
  if [ -n "${OPENROUTER_API_KEY:-}" ]; then
    .venv/bin/ortf init --api-key "$OPENROUTER_API_KEY"
  else
    .venv/bin/ortf init
  fi
else
  echo "[3/4] Existing config found at $ORTF_CFG; skipping init."
fi

if [ "$SETUP_VSCODE" = true ]; then
  echo "[3b] Configuring VS Code chatLanguageModels.json..."
  .venv/bin/ortf setup vscode --apply
fi

echo "[4/4] Starting ORTF proxy on http://127.0.0.1:$PORT ..."
echo "      Usage Dashboard: http://127.0.0.1:$PORT/"
echo "      Web Chat UI:     http://127.0.0.1:$PORT/chat"
exec .venv/bin/ortf serve --port "$PORT"
