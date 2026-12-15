---
name: run-tests
description: Run the Chiron verification script (the same checks as CI). Use when asked to test or verify the repository.
---

# Run the checks
1. `bash harness/verify.sh --fast` (default; works from any directory): backend import smoke, `ruff check app tests scripts`, `pytest tests` if `tests/test_*.py` exist, `docker compose config -q`.
2. `bash harness/verify.sh --full`: everything in `--fast` plus the three image builds (backend, `vitals_ml`, frontend) and the image checks (backend runs as uid 10001 with `/data` writable + `pip check` + app import; ML `pip check` + `import service.app, vitals_forecaster`; frontend `nginx -t`). Needs a running Docker daemon; without one those checks are SKIPPED.
3. `bash harness/verify.sh --stack`: everything in `--fast` plus `scripts/verify_stack.sh` (stack bring-up test, TASK §7: clean build, healthy services, smoke incl. one real ML prediction, error paths, ML down → safe mode, backend restart, log scan; it ends with `docker compose down -v`, so it deletes the local database volume). It can also be run alone: `bash scripts/verify_stack.sh` (`KEEP_STACK=1` leaves the stack up). How to read its summary: `docs/RUNBOOK.md`.
4. ML package tests (not part of verify.sh, run in CI job `vitals_ml`): `cd vitals_ml && python -m pytest` with Python 3.12, CPU torch 2.15.0 and `vitals_ml/requirements-dev.txt`.
5. The script installs nothing: the backend dependencies (`requirements.txt` + `requirements-dev.txt`) must already be installed. Choose the interpreter with `PYTHON=<path>`.
6. Read the summary: any FAIL makes the script exit 1. Report every SKIP together with its reason.
