#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="/tmp/quiz_menubar.pid"

# Zatrzymaj poprzednią instancję, jeśli istnieje
if [[ -f "$PID_FILE" ]]; then
  OLD_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [[ -n "$OLD_PID" ]] && kill -0 "$OLD_PID" 2>/dev/null; then
    kill -9 "$OLD_PID" 2>/dev/null || true
  fi
  rm -f "$PID_FILE"
fi
pkill -9 -f "quiz_helper.ui.menubar" 2>/dev/null || true

# Uruchom w tle odpięte od terminala, żeby Ctrl+C / zamknięcie terminala nie zawiesiło widgetu
nohup "$SCRIPT_DIR/.venv/bin/python" -m quiz_helper.ui.menubar </dev/null >/tmp/quiz_menubar.log 2>&1 &
echo "Uruchomiono widget na pasku menu (PID: $!). Aby go wyłączyć: kliknij ikonę na pasku -> Quit albo uruchom stop_menubar.sh"
