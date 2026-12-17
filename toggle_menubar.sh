#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="/tmp/quiz_menubar.pid"

is_running=0
if [[ -f "$PID_FILE" ]]; then
  OLD_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [[ -n "$OLD_PID" ]] && { kill -0 "$OLD_PID" 2>/dev/null || ps -p "$OLD_PID" >/dev/null 2>&1; }; then
    is_running=1
  fi
fi

if [[ "$is_running" -eq 0 ]] && pgrep -f "quiz_helper.ui.menubar" >/dev/null 2>&1; then
  is_running=1
fi

if [[ "$is_running" -eq 1 ]]; then
  exec "$SCRIPT_DIR/stop_menubar.sh"
else
  exec "$SCRIPT_DIR/start_menubar.sh"
fi
