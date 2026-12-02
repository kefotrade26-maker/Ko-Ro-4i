#!/usr/bin/env bash
# status.sh — show the three KoveerBridge services without changing anything.
set -u
cd "$(dirname "$0")"

is_alive() { [ -n "${1:-}" ] && kill -0 "$1" 2>/dev/null; }
pid_of() { local f="run/$1.pid"; [ -f "$f" ] && cat "$f" 2>/dev/null || echo ""; }
port_open() {
  local port="$1"
  if command -v ss >/dev/null 2>&1; then
    ss -ltn 2>/dev/null | awk '{print $4}' | grep -q ":$port\$"
  elif command -v lsof >/dev/null 2>&1; then
    lsof -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1
  else
    (echo >/dev/tcp/127.0.0.1/"$port") >/dev/null 2>&1
  fi
}

printf '\n===== KoveerBridge status =====\n'
for spec in 'runner||' 'dashboard|8080|' 'chart|8081|'; do
  IFS='|' read -r name port _ <<<"$spec"
  pid="$(pid_of "$name")"
  if is_alive "$pid"; then
    printf '[RUNNING] %-10s PID=%s' "$name" "$pid"
  else
    printf '[STOPPED] %-10s' "$name"
  fi
  if [ -n "$port" ]; then
    if port_open "$port"; then printf ' PORT=%s OPEN' "$port"; else printf ' PORT=%s CLOSED' "$port"; fi
  fi
  printf '\n'
done
printf '\nLogs: %s/logs/\n' "$(pwd)"
