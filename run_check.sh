#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="/tmp/quiz_menubar.pid"
TRIGGER_FILE="/tmp/quiz_trigger"

# Jeśli widget na pasku działa, delegujemy sprawdzenie do niego
# (dziedziczy uprawnienia Nagrywania ekranu i działa bez sandboxa Skrótów)
if [[ -f "$PID_FILE" ]]; then
  MENUBAR_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [[ -n "$MENUBAR_PID" ]] && { kill -0 "$MENUBAR_PID" 2>/dev/null || ps -p "$MENUBAR_PID" >/dev/null 2>&1; }; then
    touch "$TRIGGER_FILE"
    exit 0
  fi
fi

exec "$SCRIPT_DIR/.venv/bin/python" -m quiz_helper.cli.ask
