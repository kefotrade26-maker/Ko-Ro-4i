#!/usr/bin/env bash
# KoveerBridge — process-aware safe shutdown
set -u
cd "$(dirname "$0")" || exit 1

GREEN="\033[0;32m"; RED="\033[0;31m"
YELLOW="\033[1;33m"; BLUE="\033[0;34m"; NC="\033[0m"

log()  { echo -e "${BLUE}[koveer]${NC} $*"; }
ok()   { echo -e "${GREEN}[ ok ]${NC} $*"; }
warn() { echo -e "${YELLOW}[warn]${NC} $*"; }
err()  { echo -e "${RED}[err ]${NC} $*"; }

PROJECT_DIR="$(pwd -P)"
STOPPED=0
FAILED=0

process_cwd() {
    readlink "/proc/$1/cwd" 2>/dev/null || true
}

process_cmd() {
    [ -r "/proc/$1/cmdline" ] &&
        tr '\0' ' ' < "/proc/$1/cmdline" 2>/dev/null || true
}

is_alive() {
    [ -n "${1:-}" ] && kill -0 "$1" 2>/dev/null
}

term_with_timeout() {
    local pid="$1" timeout="${2:-8}" i=0

    kill -TERM "$pid" 2>/dev/null || return 0

    while [ "$i" -lt "$timeout" ]; do
        kill -0 "$pid" 2>/dev/null || return 0
        sleep 1
        i=$((i+1))
    done

    warn "PID $pid did not exit after SIGTERM; sending SIGKILL"
    kill -KILL "$pid" 2>/dev/null || true
    sleep 1

    if is_alive "$pid"; then
        return 1
    fi
    return 0
}

# Stop only a process whose directory and script both match.
stop_project_process() {
    local pid="$1"
    local expected="$2"
    local cwd="$3"
    local cmd="$4"

    [ "$cwd" = "$PROJECT_DIR" ] || return 2

    case "$cmd" in
        *"$expected"*) ;;
        *) return 2 ;;
    esac

    log "Stopping $expected (PID $pid)"
    if term_with_timeout "$pid" 8; then
        ok "$expected stopped (PID $pid)"
        STOPPED=$((STOPPED+1))
        return 0
    else
        err "Could not stop $expected (PID $pid)"
        FAILED=$((FAILED+1))
        return 1
    fi
}

echo
log "──── KoveerBridge process-aware stop ────"
echo

# 1. Stop processes recorded in this project's PID files.
for name in chart dashboard runner; do
    file="run/$name.pid"
    [ -f "$file" ] || continue

    pid="$(cat "$file" 2>/dev/null || true)"

    if [[ "$pid" =~ ^[0-9]+$ ]] && is_alive "$pid"; then
        cwd="$(process_cwd "$pid")"
        cmd="$(process_cmd "$pid")"

        case "$name" in
            chart)    expected="dashboard_with_chart.py" ;;
            dashboard) expected="dashboard_server_2.py" ;;
            runner)   expected="multi_runner_2.py" ;;
        esac

        stop_project_process "$pid" "$expected" "$cwd" "$cmd" || true
    fi

    rm -f "$file"
done

# 2. Scan /proc for project services missing from PID files.
#    Never stop a process outside this exact project directory.
for proc in /proc/[0-9]*; do
    [ -r "$proc/cmdline" ] || continue

    pid="${proc##*/}"
    [ "$pid" = "$$" ] && continue

    cwd="$(process_cwd "$pid")"
    [ "$cwd" = "$PROJECT_DIR" ] || continue

    cmd="$(process_cmd "$pid")"

    case "$cmd" in
        *dashboard_with_chart.py*)
            expected="dashboard_with_chart.py"
            ;;
        *dashboard_server_2.py*)
            expected="dashboard_server_2.py"
            ;;
        *multi_runner_2.py*)
            expected="multi_runner_2.py"
            ;;
        *)
            continue
            ;;
    esac

    warn "Found untracked project service: $expected (PID $pid)"
    stop_project_process "$pid" "$expected" "$cwd" "$cmd" || true
done

# 3. Clean PID files after the process scan.
mkdir -p run
rm -f run/chart.pid run/dashboard.pid run/runner.pid

# 4. Verify HTTP services are no longer responding.
echo
log "Checking project ports..."

for port in 8080 8081; do
    if command -v curl >/dev/null 2>&1 &&
       curl --connect-timeout 2 -sS \
            "http://127.0.0.1:$port/" \
            -o /dev/null 2>/dev/null; then
        warn "Port $port still responds"
        FAILED=$((FAILED+1))
    else
        ok "Port $port has no responding HTTP service"
    fi
done

echo
log "Stopped processes: $STOPPED"

if [ "$FAILED" -gt 0 ]; then
    err "Shutdown verification found $FAILED issue(s)"
    exit 1
fi

ok "All detected KoveerBridge services stopped"
echo
