#!/usr/bin/env bash
# Chiron verification entry point (mirrors .github/workflows/ci.yml, CONV §3).
# Usage: bash harness/verify.sh [--fast|--full|--stack]
#   --fast (default): backend import smoke, ruff check app tests scripts, pytest (if tests exist), compose config
#   --full:           --fast + docker builds of the 3 images (backend, vitals_ml, frontend) + image checks
#   --stack:          --fast + scripts/verify_stack.sh (stack bring-up test, TASK §7); SKIP if the script is missing
# Does not install anything. Set PYTHON to choose the interpreter (default: python3, then python).
set -euo pipefail

MODE="${1:---fast}"
case "$MODE" in
  --fast|--full|--stack) ;;
  *) echo "Usage: bash harness/verify.sh [--fast|--full|--stack]" >&2; exit 2 ;;
esac

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONDONTWRITEBYTECODE=1

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  if command -v python3 >/dev/null 2>&1 && python3 -c "" >/dev/null 2>&1; then PY=python3; else PY=python; fi
fi

RESULTS=()
FAILED=0
record() { # status name [note]
  RESULTS+=("$1  $2${3:+ ($3)}")
  if [ "$1" = "FAIL" ]; then FAILED=1; fi
}
run() { # name command...
  local name="$1"; shift
  echo "==> $name"
  if "$@"; then record PASS "$name"; else record FAIL "$name"; fi
}

# --- fast checks ---
run "backend import smoke (app.main:app)" "$PY" -c "from app.main import app; print(app.title)"

if "$PY" -m ruff --version >/dev/null 2>&1; then
  run "ruff check app tests scripts" "$PY" -m ruff check --no-cache app tests scripts
else
  echo "notice: ruff not installed for $PY (requirements-dev.txt); lint skipped."
  record SKIP "ruff check app tests scripts" "ruff not installed"
fi

if find tests -name 'test_*.py' 2>/dev/null | grep -q .; then
  run "pytest tests" "$PY" -m pytest tests
else
  echo "notice: no tests/test_*.py yet; test step skipped (same as CI)."
  record SKIP "pytest tests" "no tests yet"
fi

HAVE_DOCKER=0
if command -v docker >/dev/null 2>&1; then HAVE_DOCKER=1; fi
if [ "$HAVE_DOCKER" = 1 ]; then
  run "docker compose config" docker compose config -q
else
  echo "notice: docker CLI not found; compose config skipped."
  record SKIP "docker compose config" "docker not installed"
fi

# --- full checks ---
if [ "$MODE" = "--full" ]; then
  IMAGE_CHECKS=(
    "build backend image"
    "backend image checks (uid 10001, /data writable, pip check, app import)"
    "build ML image"
    "ML image checks (pip check, service.app, vitals_forecaster)"
    "build frontend image"
    "frontend image check (nginx -t)"
  )
  if [ "$HAVE_DOCKER" = 1 ] && docker info >/dev/null 2>&1; then
    run "${IMAGE_CHECKS[0]}" docker build -t chiron:verify -f Dockerfile .
    run "${IMAGE_CHECKS[1]}" docker run --rm chiron:verify sh -c \
      'test "$(id -u)" = 10001 && touch /data/.write-test && pip check && python -c "from app.main import app; print(app.title)"'
    run "${IMAGE_CHECKS[2]}" docker build -t chiron-ml:verify -f vitals_ml/Dockerfile vitals_ml
    run "${IMAGE_CHECKS[3]}" docker run --rm chiron-ml:verify sh -c \
      "pip check && python -c 'import service.app, vitals_forecaster'"
    run "${IMAGE_CHECKS[4]}" docker build -t chiron-frontend:verify -f frontend/Dockerfile frontend
    run "${IMAGE_CHECKS[5]}" docker run --rm chiron-frontend:verify nginx -t
  else
    echo "notice: no Docker daemon available; image builds and image checks skipped."
    for n in "${IMAGE_CHECKS[@]}"; do record SKIP "$n" "no Docker daemon"; done
  fi
fi

# --- stack bring-up test ---
if [ "$MODE" = "--stack" ]; then
  if [ -f scripts/verify_stack.sh ]; then
    run "scripts/verify_stack.sh" bash scripts/verify_stack.sh
  else
    echo "notice: scripts/verify_stack.sh not found; stack test skipped."
    record SKIP "scripts/verify_stack.sh" "script not present yet"
  fi
fi

echo
echo "===== verify.sh $MODE summary ====="
printf '%s\n' "${RESULTS[@]}"
if [ "$FAILED" = 1 ]; then echo "RESULT: FAIL"; exit 1; fi
echo "RESULT: PASS"
