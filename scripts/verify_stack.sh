#!/usr/bin/env bash
# Chiron stack bring-up test (tasks/T001 §7). Usage: bash scripts/verify_stack.sh
#   1 compose down -v · 2 build --no-cache · 3 up -d · 4 wait healthy · 5 smoke tests
#   6 error paths (invalid input, ML unavailable) · 7 restart backend · 8 log scan · 9 summary
# Exits 0 only when every check passed. Needs on the host: docker (or podman) + compose
# (Docker Compose v2 or podman-compose) + curl + timeout (coreutils). The websocket/REST client (scripts/smoke_ws.py)
# runs inside the backend container. Docs: docs/RUNBOOK.md "Stack verification".
#
# Environment:
#   HEALTH_TIMEOUT=180       seconds to wait for all services to be healthy (step 4, step 7)
#   ML_RECOVER_TIMEOUT=90    seconds to wait for /ready mode ml (start, after ML restart, after restart)
#   SMOKE_READINGS=330       readings sent for the ML prediction, integer 301..1000 (warm-up needs > 300;
#                            the history check reads them back with limit=1000, the API maximum)
#   EXEC_TIMEOUT=600         seconds before a `docker compose exec` call is killed (coreutils timeout)
#   KEEP_STACK=1             leave the stack running at the end (default: docker compose down -v)
#   SKIP_BUILD=1             skip step 2 (reuse images; the result is then not a clean-build proof)
#   BACKEND_URL / FRONTEND_URL  host URLs (default http://localhost:8001 / http://localhost:8080)
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 2

HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-180}"
ML_RECOVER_TIMEOUT="${ML_RECOVER_TIMEOUT:-90}"
SMOKE_READINGS="${SMOKE_READINGS:-330}"
KEEP_STACK="${KEEP_STACK:-0}"
SKIP_BUILD="${SKIP_BUILD:-0}"
BACKEND_URL="${BACKEND_URL:-http://localhost:8001}"
FRONTEND_URL="${FRONTEND_URL:-http://localhost:8080}"
EXEC_TIMEOUT="${EXEC_TIMEOUT:-600}"
SERVICES=(vitals_ml backend frontend)
LOG_PATTERN='Traceback \(most recent call last\)|Exception in ASGI application|Unhandled exception|unhandled exception'

# Usage errors exit 2 before anything touches the stack.
if ! [[ $SMOKE_READINGS =~ ^[0-9]+$ ]] || [ "$SMOKE_READINGS" -lt 301 ] || [ "$SMOKE_READINGS" -gt 1000 ]; then
  echo "SMOKE_READINGS must be an integer in 301..1000 (got '$SMOKE_READINGS')" >&2
  exit 2
fi
if ! [[ $EXEC_TIMEOUT =~ ^[0-9]+$ ]] || [ "$EXEC_TIMEOUT" -lt 1 ]; then
  echo "EXEC_TIMEOUT must be a positive integer (got '$EXEC_TIMEOUT')" >&2
  exit 2
fi
for tool in docker curl timeout; do
  command -v "$tool" >/dev/null 2>&1 || { echo "missing required tool: $tool" >&2; exit 2; }
done

LOG_DIR="$(mktemp -d "${TMPDIR:-/tmp}/verify_stack.XXXXXX")"
RESULTS=()
FAILED=0
SUMMARY_DONE=0

dc() { docker compose "$@"; }
# dc_exec args... — `docker compose exec` bounded by EXEC_TIMEOUT (coreutils timeout; rc 124 = killed)
dc_exec() { timeout -k 10 "$EXEC_TIMEOUT" docker compose exec "$@"; }

record() { # status name [detail]
  RESULTS+=("$1|$2|${3:-}")
  printf '    [%s] %s%s\n' "$1" "$2" "${3:+ — $3}"
  if [ "$1" = "FAIL" ]; then FAILED=1; fi
}

step() { echo; echo "==> $*"; }

# shellcheck disable=SC2329 # summary and cleanup are invoked from the EXIT trap
summary() {
  [ "$SUMMARY_DONE" = 1 ] && return
  SUMMARY_DONE=1
  echo
  echo "===== verify_stack.sh summary ====="
  printf '%-4s  %-62s  %s\n' "RES" "CHECK" "DETAIL"
  printf '%-4s  %-62s  %s\n' "----" "--------------------------------------------------------------" "------"
  local row st name detail pass=0 fail=0 skip=0
  for row in "${RESULTS[@]}"; do
    IFS='|' read -r st name detail <<<"$row"
    printf '%-4s  %-62s  %s\n' "$st" "$name" "$detail"
    case "$st" in PASS) pass=$((pass + 1)) ;; FAIL) fail=$((fail + 1)) ;; *) skip=$((skip + 1)) ;; esac
  done
  echo "-----"
  echo "PASS $pass · FAIL $fail · SKIP $skip · logs: $LOG_DIR"
  if [ "$FAILED" = 1 ]; then echo "RESULT: FAIL"; else echo "RESULT: PASS"; fi
}

# shellcheck disable=SC2329 # invoked from the EXIT trap
cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  [ "$rc" = 0 ] && [ "$FAILED" = 1 ] && rc=1
  summary
  if [ "$KEEP_STACK" = 1 ]; then
    echo "KEEP_STACK=1: stack left running (stop with: docker compose down -v)"
  else
    echo "Cleaning up: docker compose down -v"
    dc down -v >>"$LOG_DIR/down.log" 2>&1 || echo "warning: docker compose down -v failed (see $LOG_DIR/down.log)"
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'echo "interrupted"; FAILED=1; exit 130' INT TERM

abort() { # reason — stop here (later steps make no sense); cleanup prints the summary
  record FAIL "aborted" "$1"
  exit 1
}

# run_logged name logfile command... — run quietly, record PASS/FAIL, show the log tail on failure
run_logged() {
  local name="$1" log="$2"; shift 2
  if "$@" >"$log" 2>&1; then
    record PASS "$name"
    return 0
  fi
  record FAIL "$name" "see $log"
  tail -n 40 "$log" | sed 's/^/      | /'
  return 1
}

# ------------------------------------------------------------------ container state helpers
# One line per compose container: "<service> <state> <health>". Uses `docker inspect` on the ids from
# `docker compose ps -q` (identical for Docker Compose v2 and podman-compose).
service_states() {
  local ids
  ids="$(dc ps -q 2>/dev/null)"
  [ -n "$ids" ] || return 0
  # shellcheck disable=SC2086 # word splitting of the id list is intended
  docker inspect --format \
    '{{index .Config.Labels "com.docker.compose.service"}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
    $ids 2>/dev/null
}

health_of() { service_states | awk -v s="$1" '$1 == s { print $3; exit }'; }

container_of() { # service -> container id
  local id
  for id in $(dc ps -q 2>/dev/null); do
    if [ "$(docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}}' "$id" 2>/dev/null)" = "$1" ]; then
      echo "$id"; return 0
    fi
  done
  return 1
}

# wait_healthy timeout service... — 0 when all listed services are healthy before the timeout
wait_healthy() {
  local timeout="$1"; shift
  local start now s h pending
  start=$(date +%s)
  while :; do
    pending=()
    for s in "$@"; do
      h="$(health_of "$s")"
      [ "$h" = "healthy" ] || pending+=("$s:${h:-missing}")
    done
    [ "${#pending[@]}" = 0 ] && return 0
    now=$(date +%s)
    if [ $((now - start)) -ge "$timeout" ]; then
      echo "    timeout after ${timeout}s; not healthy: ${pending[*]}"
      echo "    --- docker compose ps"
      dc ps 2>&1 | sed 's/^/      | /'
      for s in "${pending[@]}"; do
        s="${s%%:*}"
        echo "    --- logs of $s (last 100 lines)"
        dc logs --tail 100 "$s" 2>&1 | sed 's/^/      | /'
      done
      return 1
    fi
    sleep 3
  done
}

# ------------------------------------------------------------------ HTTP helpers (host side)
http_code() { # url -> status code on stdout (000 = no answer), body in $LOG_DIR/body
  local code
  : >"$LOG_DIR/body"
  code="$(curl -s -o "$LOG_DIR/body" -w '%{http_code}' --max-time 10 "$1" 2>/dev/null)"
  echo "${code:-000}"
}

check_http() { # name url expected_code [body_regex]
  local code body
  code="$(http_code "$2")"
  body="$(head -c 300 "$LOG_DIR/body" 2>/dev/null | tr -d '\n')"
  if [ "$code" = "$3" ] && { [ -z "${4:-}" ] || grep -Eq -- "$4" "$LOG_DIR/body"; }; then
    record PASS "$1" "$code ${body:0:80}"
  else
    record FAIL "$1" "HTTP $code (want $3${4:+, body ~ /$4/}) ${body:0:120}"
  fi
}

# ------------------------------------------------------------------ smoke client (in the backend container)
SMOKE_LAST_DETAIL=""
# smoke step phase [args...] — runs scripts/smoke_ws.py inside the backend container and turns its JSON lines
# ({"check","status","detail"}) into summary rows. Returns the client exit code. The exec is bounded
# by EXEC_TIMEOUT (dc_exec; rc 124 = killed).
# A non-zero exit always yields at least one FAIL row (no result lines, or only PASS rows + rc != 0).
smoke() {
  local label="$1"; shift
  local out rc line n=0 nfail=0
  out="$(dc_exec -T -e SMOKE_READINGS="$SMOKE_READINGS" backend python - "$@" <scripts/smoke_ws.py 2>>"$LOG_DIR/smoke.stderr")"
  rc=$?
  printf '%s\n' "$out" >>"$LOG_DIR/smoke.jsonl"
  local re='^\{"check": "(.*)", "status": "(PASS|FAIL)", "detail": "(.*)"\}$'
  while IFS= read -r line; do
    if [[ $line =~ $re ]]; then
      n=$((n + 1))
      SMOKE_LAST_DETAIL="${BASH_REMATCH[3]//\\\"/\"}"
      [ "${BASH_REMATCH[2]}" = "FAIL" ] && nfail=$((nfail + 1))
      record "${BASH_REMATCH[2]}" "$label ${BASH_REMATCH[1]}" "$SMOKE_LAST_DETAIL"
    elif [ -n "$line" ]; then
      echo "      | $line"
    fi
  done <<<"$out"
  if [ "$n" = 0 ]; then
    record FAIL "$label smoke_ws.py $*" "exit $rc, no result lines (see $LOG_DIR/smoke.stderr)"
    tail -n 20 "$LOG_DIR/smoke.stderr" | sed 's/^/      | /'
    [ "$rc" = 0 ] && rc=1
  elif [ "$rc" != 0 ] && [ "$nfail" = 0 ]; then
    local why="client exit $rc"
    [ "$rc" = 124 ] && why="client killed after EXEC_TIMEOUT=${EXEC_TIMEOUT}s (exit 124)"
    record FAIL "$label smoke_ws.py $* exit code" "$why with only PASS rows (see $LOG_DIR/smoke.stderr)"
    tail -n 20 "$LOG_DIR/smoke.stderr" | sed 's/^/      | /'
  fi
  return "$rc"
}

echo "Chiron stack verification — $(date -u +%Y-%m-%dT%H:%M:%SZ) — logs in $LOG_DIR"
docker compose version 2>/dev/null | tail -n 2 | sed 's/^/    /'

# 1 ---------------------------------------------------------------- clean state
step "1. docker compose down -v (clean state)"
run_logged "1 compose down -v (clean state)" "$LOG_DIR/1-down.log" dc down -v || abort "cannot reset the stack"

# 2 ---------------------------------------------------------------- build
step "2. docker compose build --no-cache"
if [ "$SKIP_BUILD" = 1 ]; then
  record SKIP "2 compose build --no-cache" "SKIP_BUILD=1"
else
  run_logged "2 compose build --no-cache" "$LOG_DIR/2-build.log" dc build --no-cache || abort "build failed"
fi

# 3 ---------------------------------------------------------------- up
step "3. docker compose up -d"
run_logged "3 compose up -d" "$LOG_DIR/3-up.log" dc up -d || abort "up failed"

# 4 ---------------------------------------------------------------- healthy
step "4. wait for ${SERVICES[*]} healthy (timeout ${HEALTH_TIMEOUT}s)"
t0=$(date +%s)
if wait_healthy "$HEALTH_TIMEOUT" "${SERVICES[@]}"; then
  record PASS "4 all services healthy" "${SERVICES[*]} in $(( $(date +%s) - t0 ))s"
else
  record FAIL "4 all services healthy" "timeout ${HEALTH_TIMEOUT}s"
  abort "services not healthy"
fi

# 5 ---------------------------------------------------------------- smoke
step "5. smoke tests"
check_http "5 GET :8001/health -> 200" "$BACKEND_URL/health" 200 '"status": ?"ok"'
check_http "5 GET :8001/ready -> 200" "$BACKEND_URL/ready" 200 '"status": ?"ok"'
check_http "5 GET :8080/ (frontend) -> 200" "$FRONTEND_URL/" 200 '<html'
check_http "5 GET :8080/healthz -> 200" "$FRONTEND_URL/healthz" 200 'ok'
check_http "5 GET :8080/health (proxy) -> 200" "$FRONTEND_URL/health" 200 '"status": ?"ok"'
check_http "5 GET :8080/ready (proxy) -> 200" "$FRONTEND_URL/ready" 200 '"status": ?"ok"'
check_http "5 GET :8080/api/v1/crew (proxy) -> 200" "$FRONTEND_URL/api/v1/crew" 200 '^\['

# The API base configured in the frontend container (BACKEND_UPSTREAM) is reachable from it.
# shellcheck disable=SC2016 # $BACKEND_UPSTREAM expands inside the frontend container
if out="$(dc_exec -T frontend sh -c 'wget -q -O - "http://${BACKEND_UPSTREAM}/health"' 2>>"$LOG_DIR/smoke.stderr")" \
  && printf '%s' "$out" | grep -Eq '"status": ?"ok"'; then
  record PASS "5 frontend container -> http://\$BACKEND_UPSTREAM/health" "$out"
else
  record FAIL "5 frontend container -> http://\$BACKEND_UPSTREAM/health" "${out:-no answer}"
fi

# The backend may still be handshaking with the ML service right after it turned healthy.
smoke 5 wait_mode ml "$ML_RECOVER_TIMEOUT"
# REST groups (crew, latest, history, PUT baseline), ML prediction over /ws/vitals, dashboard
# through ws://frontend:8080/ws/dashboard.
smoke 5 main

# 6 ---------------------------------------------------------------- error paths
step "6. error paths: invalid input (REST 422/404, ws invalid_message/invalid_json)"
smoke 6 errors
check_http "6 GET :8080/api/v1/crew/bad!id/latest (proxy) -> 422" "$FRONTEND_URL/api/v1/crew/bad!id/latest" 422 '"code": ?"invalid_id"'

step "6. error paths: ML unavailable (docker compose stop vitals_ml)"
if run_logged "6 compose stop vitals_ml" "$LOG_DIR/6-stop-ml.log" dc stop vitals_ml; then
  smoke 6 safe
  check_http "6 ML down: GET :8001/ready -> 200 mode safe" "$BACKEND_URL/ready" 200 '"mode": ?"safe"'
  h="$(health_of backend)"
  if [ "$h" = "healthy" ]; then record PASS "6 ML down: backend container healthy"; else
    record FAIL "6 ML down: backend container healthy" "health=${h:-missing}"; fi
fi
run_logged "6 compose start vitals_ml" "$LOG_DIR/6-start-ml.log" dc start vitals_ml
if wait_healthy "$HEALTH_TIMEOUT" vitals_ml; then record PASS "6 vitals_ml healthy again"; else
  record FAIL "6 vitals_ml healthy again" "timeout ${HEALTH_TIMEOUT}s"; fi
smoke 6 wait_mode ml "$ML_RECOVER_TIMEOUT"

# 7 ---------------------------------------------------------------- restart
step "7. restart check: docker compose restart backend"
crew_before="" hist_before=""
if smoke 7 counts && [[ $SMOKE_LAST_DETAIL =~ crew=([0-9]+)\ history=([0-9]+) ]]; then
  crew_before="${BASH_REMATCH[1]}" hist_before="${BASH_REMATCH[2]}"
fi
backend_id_before="$(container_of backend || true)"
if run_logged "7 compose restart backend" "$LOG_DIR/7-restart.log" dc restart backend; then
  sleep 2 # let the healthcheck see the new process, not the old state
  t0=$(date +%s)
  if wait_healthy "$HEALTH_TIMEOUT" "${SERVICES[@]}"; then
    record PASS "7 all services healthy after restart" "$(( $(date +%s) - t0 ))s"
  else
    record FAIL "7 all services healthy after restart" "timeout ${HEALTH_TIMEOUT}s"
  fi
  backend_id_after="$(container_of backend || true)"
  if [ -n "$backend_id_before" ] && [ "$backend_id_before" = "$backend_id_after" ]; then
    record PASS "7 backend restarted in place (same container id)" "${backend_id_after:0:12}"
  else
    record FAIL "7 backend restarted in place (same container id)" "${backend_id_before:0:12} -> ${backend_id_after:0:12}"
  fi
  check_http "7 GET :8001/health -> 200 after restart" "$BACKEND_URL/health" 200 '"status": ?"ok"'
  smoke 7 wait_mode ml "$ML_RECOVER_TIMEOUT"
  if [ -n "$crew_before" ]; then
    smoke 7 after_restart "$crew_before" "$hist_before"
  else
    record FAIL "7 persisted data survives restart" "no counts before the restart"
  fi
fi

# 8 ---------------------------------------------------------------- log scan
step "8. scan container logs for tracebacks / unhandled exceptions"
for s in "${SERVICES[@]}"; do
  id="$(container_of "$s" || true)"
  if [ -z "$id" ]; then record FAIL "8 logs of $s: no Traceback" "container not found"; continue; fi
  log="$LOG_DIR/8-logs-$s.log"
  timeout -k 5 60 docker logs "$id" >"$log" 2>&1
  rc=$?
  if [ "$rc" != 0 ]; then
    record FAIL "8 logs of $s: no Traceback" "docker logs failed (exit $rc), see $log"
    tail -n 10 "$log" | sed 's/^/      | /'
    continue
  fi
  lines="$(wc -l <"$log")"
  # The backend always logs (uvicorn start-up, JSON request/ws logs): an empty log means we read nothing.
  if [ "$s" = backend ] && [ "$lines" = 0 ]; then
    record FAIL "8 logs of $s: no Traceback" "empty log output: nothing was scanned"
    continue
  fi
  hits="$(grep -Ec -- "$LOG_PATTERN" "$log")"
  if [ "$hits" = 0 ]; then
    record PASS "8 logs of $s: no Traceback" "$lines lines scanned"
  else
    record FAIL "8 logs of $s: no Traceback" "$hits match(es), see $log"
    grep -En -m 5 -A 3 -- "$LOG_PATTERN" "$log" | sed 's/^/      | /'
  fi
done

# 9 ---------------------------------------------------------------- summary (cleanup trap)
step "9. summary"
[ "$FAILED" = 1 ] && exit 1
exit 0
