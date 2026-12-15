"""Offline tests for T001 I5: scripts/verify_stack.sh, scripts/smoke_ws.py, docs/RUNBOOK.md,
docs/IMPLEMENTATION_PLAN.md and the D33 fixes (cd.yml GIT_SHA build-arg, frontend ?mode= guard).

Fast and offline: no Docker, no network, no stack. Sources: TASK T001 §6 (deliverables) and §7 (stack
bring-up steps 1-9), progress/T001 D32-D35 and the "I5 implement" entry.

How each file is checked:
- verify_stack.sh is read as text (bash functions are cut by `name() {` ... `}` at column 0) and checked
  with `bash -n` (syntax only; the script itself is never executed). The regexes it uses to parse the
  smoke client output, the persisted counts and the log scan are extracted and applied in Python to the
  real output of smoke_ws.py, so the two files cannot drift apart.
- smoke_ws.py is import-safe (module level only reads the environment). It is loaded from its path as a
  fresh module per test; its network functions (`http`, `connect`) are replaced by fakes so the phases and
  the schema checks run without a stack. Valid fixtures are built with app/schemas.py (the contract).
- frontend/index.html: the D33 guard is checked statically and, when `node` is installed, the two
  extracted lines (guard + dispatch) are executed in node with stub connectors.
"""

import ast
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import types
import typing
import urllib.error
from pathlib import Path

import pytest
import yaml

from app import schemas
from app.services import frontend_mapper, news2, triage

ROOT = Path(__file__).resolve().parents[1]
VERIFY_STACK = ROOT / "scripts" / "verify_stack.sh"
SMOKE = ROOT / "scripts" / "smoke_ws.py"
RUNBOOK = ROOT / "docs" / "RUNBOOK.md"
PLAN = ROOT / "docs" / "IMPLEMENTATION_PLAN.md"
VERIFY = ROOT / "harness" / "verify.sh"
CI = ROOT / ".github" / "workflows" / "ci.yml"
CD = ROOT / ".github" / "workflows" / "cd.yml"
RUFF_TOML = ROOT / "ruff.toml"
ML_DOCKERFILE = ROOT / "vitals_ml" / "Dockerfile"
INDEX = ROOT / "frontend" / "index.html"

STALE = re.compile(r"ml_worker|autogluon", re.I)
# A sensitive name followed by an assignment of a literal value (a `${VAR}` reference is fine).
HARDCODED_SECRET = re.compile(
    r"(TOKEN|PASSW(OR)?D|SECRET|API_?KEY|PRIVATE_?KEY)\w*\s*[:=]\s*[\"']?[A-Za-z0-9+/_-]{4,}", re.I
)
PHASES = {"main", "errors", "wait_mode", "safe", "counts", "after_restart"}
SMOKE_ENV = ("SMOKE_API", "SMOKE_INGEST_WS", "SMOKE_DASHBOARD_WS", "SMOKE_READINGS")


def read(path: Path) -> str:
    assert path.is_file(), f"missing file: {path.relative_to(ROOT)}"
    return path.read_text(encoding="utf-8")


# ============================================================================= verify_stack.sh helpers


@pytest.fixture(scope="module")
def vs_text() -> str:
    return read(VERIFY_STACK)


def bash_function(text: str, name: str) -> str:
    """Body of a top-level bash function `name() {` ... `}` (closing brace at column 0)."""
    m = re.search(rf"^{re.escape(name)}\(\)\s*\{{", text, re.M)
    assert m, f"verify_stack.sh: function {name}() not found"
    end = re.search(r"^\}", text[m.end() :], re.M)
    assert end, f"verify_stack.sh: end of function {name}() not found"
    return text[m.end() : m.end() + end.start()]


def main_body(text: str) -> str:
    """Script text after the last top-level function definition, without comment lines."""
    last = 0
    for m in re.finditer(r"^[A-Za-z_][\w]*\(\)\s*\{", text, re.M):
        end = re.search(r"^\}", text[m.end() :], re.M)
        assert end
        last = max(last, m.end() + end.end())
    return "\n".join(line for line in text[last:].splitlines() if not line.lstrip().startswith("#"))


def bash_default(text: str, var: str) -> str:
    m = re.search(rf'^{var}="\$\{{{var}:-([^}}]*)\}}"', text, re.M)
    assert m, f'verify_stack.sh must define {var}="${{{var}:-<default>}}"'
    return m.group(1)


def single_quoted(text: str, assignment: str) -> str:
    """Value of `<assignment>='...'` (bash single-quoted string)."""
    m = re.search(rf"{assignment}='([^']*)'", text)
    assert m, f"verify_stack.sh: {assignment}='...' not found"
    return m.group(1)


COMPOSE = r"(?:\bdc|\bdocker\s+compose)"


def command_pos(body: str, pattern: str) -> int:
    """Offset of the first line that RUNS `pattern` (not echo/step/record text)."""
    offset = 0
    for line in body.splitlines(keepends=True):
        stripped = line.lstrip()
        if not stripped.startswith(("echo", "step", "record", "printf")) and re.search(pattern, line):
            return offset
        offset += len(line)
    raise AssertionError(f"verify_stack.sh main body never runs /{pattern}/")


# ============================================================================= verify_stack.sh: shell


def test_verify_stack_is_bash_and_syntax_ok():
    text = read(VERIFY_STACK)
    assert text.startswith(("#!/usr/bin/env bash", "#!/bin/bash")), "verify_stack.sh must be a bash script"
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not installed (the static checks in this file still cover the script)")
    result = subprocess.run([bash, "-n", str(VERIFY_STACK)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, f"bash -n failed:\n{result.stderr}"


def test_verify_stack_is_strict(vs_text):
    """`set -euo pipefail`, or `-uo pipefail` plus explicit failure tracking (FAILED -> non-zero exit)."""
    m = re.search(r"^set\s+-([a-z]+)(\s+-o\s+pipefail|o\s+pipefail)?", vs_text, re.M)
    assert m, "verify_stack.sh must call `set` with strict options near the top"
    flags = m.group(1)
    assert "u" in flags, "verify_stack.sh must use `set -u` (unset variables are errors)"
    assert re.search(r"^set\s+-[a-z]*o\s+pipefail\b|^set\s+.*-o\s+pipefail\b", vs_text, re.M), (
        "verify_stack.sh must use pipefail"
    )
    if "e" not in flags:
        # Equivalent strictness without -e: every FAIL row sets FAILED and the exit code follows it.
        record = bash_function(vs_text, "record")
        assert re.search(r'"FAIL"\s*\]\s*;\s*then\s+FAILED=1', record), "record FAIL must set FAILED=1"
        assert re.search(r'\[\s*"\$FAILED"\s*=\s*1\s*\]\s*&&\s*exit\s+1', main_body(vs_text)), (
            'without set -e the script must end with `[ "$FAILED" = 1 ] && exit 1`'
        )


def test_verify_stack_trap_runs_cleanup_and_summary(vs_text):
    assert re.search(r"^trap\s+cleanup\s+EXIT\b", vs_text, re.M), "a trap on EXIT must run cleanup"
    m = re.search(r"^trap\s+'([^']*)'\s+INT\s+TERM\b", vs_text, re.M) or re.search(
        r"^trap\s+(\S+)\s+INT\s+TERM\b", vs_text, re.M
    )
    assert m, "INT/TERM must be trapped (Ctrl-C still cleans up)"
    assert re.search(r"\bexit\s+(1\d\d|[1-9])\b", m.group(1)) or m.group(1) == "cleanup", (
        "an interrupt must end with a non-zero exit (which runs the EXIT cleanup)"
    )
    cleanup = bash_function(vs_text, "cleanup")
    assert re.search(r"^\s*summary\b", cleanup, re.M), "cleanup must print the summary"
    assert re.search(r"trap\s+-\s+EXIT", cleanup), "cleanup must clear its trap (no double run)"
    assert re.search(r"\[\s*\"\$FAILED\"\s*=\s*1\s*\]\s*&&\s*rc=1", cleanup), (
        "cleanup must turn a recorded failure into a non-zero exit code"
    )
    assert re.search(r'exit\s+"?\$rc"?', cleanup), "cleanup must exit with the computed code"


def test_verify_stack_cleanup_honours_keep_stack(vs_text):
    assert bash_default(vs_text, "KEEP_STACK") == "0", "default must clean up (KEEP_STACK=0)"
    cleanup = bash_function(vs_text, "cleanup")
    m = re.search(r'if\s+\[\s*"\$KEEP_STACK"\s*=\s*1\s*\]\s*;\s*then(.*?)\belse\b(.*?)\bfi\b', cleanup, re.S)
    assert m, 'cleanup must branch on `if [ "$KEEP_STACK" = 1 ]; then ... else ... fi`'
    keep, clean = m.group(1), m.group(2)

    def runs_down(block: str) -> bool:
        return any(
            re.match(rf"{COMPOSE}\s+down\s+-v\b", line.strip())
            for line in block.splitlines()
            if not line.strip().startswith("echo")
        )

    assert not runs_down(keep), "KEEP_STACK=1 must leave the stack running"
    assert runs_down(clean), "without KEEP_STACK the cleanup must run `docker compose down -v`"


def test_verify_stack_dc_wrapper_is_docker_compose(vs_text):
    assert re.search(r'^dc\(\)\s*\{\s*docker\s+compose\s+"\$@"\s*;\s*\}', vs_text, re.M), (
        "dc() must be a thin wrapper around `docker compose` (if renamed, update COMPOSE in this test)"
    )


def test_verify_stack_runs_task_section7_steps_in_order(vs_text):
    body = main_body(vs_text)
    order = [
        ("1 down -v", rf"{COMPOSE}\s+down\s+-v\b"),
        ("2 build --no-cache", rf"{COMPOSE}\s+build\s+--no-cache\b"),
        ("3 up -d", rf"{COMPOSE}\s+up\s+-d\b"),
        ("4 wait healthy", r'wait_healthy\s+"\$HEALTH_TIMEOUT"'),
        ("5 /health", r"check_http\b[^\n]*/health\"\s+200\b"),
        ("6 stop vitals_ml", rf"{COMPOSE}\s+stop\s+vitals_ml\b"),
        ("6 start vitals_ml", rf"{COMPOSE}\s+start\s+vitals_ml\b"),
        ("7 restart backend", rf"{COMPOSE}\s+restart\s+backend\b"),
        ("8 log scan", r'grep\s+-Ec\s+--\s+"\$LOG_PATTERN"'),
    ]
    positions = [(name, command_pos(body, pattern)) for name, pattern in order]
    names_sorted = [name for name, _ in sorted(positions, key=lambda p: p[1])]
    assert names_sorted == [name for name, _ in order], f"TASK §7 steps out of order: {names_sorted}"


@pytest.mark.parametrize("path, code", [("/health", "200"), ("/ready", "200")])
def test_verify_stack_checks_health_and_ready_with_curl(vs_text, path, code):
    http_code = bash_function(vs_text, "http_code")
    assert re.search(r"\bcurl\b[^\n]*%\{http_code\}", http_code), "HTTP checks must use curl's status code"
    assert re.search(r"--max-time\s+\d+", http_code), "curl must have a timeout"
    calls = re.findall(rf'check_http\s+"[^"]*"\s+"\$BACKEND_URL{re.escape(path)}"\s+(\d+)', vs_text)
    assert calls and set(calls) == {code}, f"GET {path} on the backend must be checked for {code}"


def test_verify_stack_backend_and_frontend_urls_default_to_published_ports(vs_text):
    assert bash_default(vs_text, "BACKEND_URL") == "http://localhost:8001"
    assert bash_default(vs_text, "FRONTEND_URL") == "http://localhost:8080"
    assert re.search(r'check_http\s+"[^"]*"\s+"\$FRONTEND_URL/"\s+200\b', vs_text), (
        "the frontend page must be checked for 200 (TASK §7 step 5)"
    )
    assert re.search(r"exec\s+-T\s+frontend\b[^\n]*BACKEND_UPSTREAM", vs_text), (
        "the configured API base must be reached from the frontend container (TASK §7 step 5)"
    )


def test_verify_stack_health_wait_has_timeout_180_and_dumps_ps_and_logs(vs_text):
    assert bash_default(vs_text, "HEALTH_TIMEOUT") == "180", "HEALTH_TIMEOUT default must be 180 s"
    body = bash_function(vs_text, "wait_healthy")
    m = re.search(r'-ge\s+"\$timeout"\s*\]\s*;\s*then(.*?)return\s+1', body, re.S)
    assert m, "wait_healthy must compare the elapsed time with the timeout and return 1"
    on_timeout = m.group(1)
    assert re.search(rf"{COMPOSE}\s+ps\b", on_timeout), "on timeout: dump `docker compose ps`"
    assert re.search(rf"{COMPOSE}\s+logs\b[^\n]*\"\$s\"", on_timeout), (
        "on timeout: dump the logs of every service that is not healthy"
    )
    assert re.search(r'\[\s*"\$h"\s*=\s*"healthy"\s*\]', body), "only `healthy` counts as ready"
    step4 = re.search(
        r'if\s+wait_healthy\s+"\$HEALTH_TIMEOUT"\s+"\$\{SERVICES\[@\]\}"(.*?)\bfi\b', vs_text, re.S
    )
    assert step4 and re.search(r"\babort\b", step4.group(1)), "step 4 timeout must abort the run"
    services = re.search(r"^SERVICES=\(([^)]*)\)", vs_text, re.M)
    assert services and set(services.group(1).split()) == {"vitals_ml", "backend", "frontend"}


def test_verify_stack_abort_and_summary_exit_non_zero(vs_text):
    abort = bash_function(vs_text, "abort")
    assert re.search(r"record\s+FAIL\b", abort) and re.search(r"\bexit\s+1\b", abort), (
        "abort must record a FAIL row and exit 1"
    )
    summary = bash_function(vs_text, "summary")
    assert "RESULT: FAIL" in summary and "RESULT: PASS" in summary, "summary must print the overall result"
    assert re.search(r"for\s+row\s+in\s+\"\$\{RESULTS\[@\]\}\"", summary), "summary must list every row"
    assert re.search(r"SUMMARY_DONE", summary), "summary must print only once"


def test_verify_stack_log_scan_pattern_finds_tracebacks(vs_text):
    pattern = re.compile(single_quoted(vs_text, "LOG_PATTERN"))  # ERE subset == Python syntax here
    assert pattern.search("Traceback (most recent call last):")
    assert pattern.search("ERROR:    Exception in ASGI application")
    for clean in (
        '{"level": "INFO", "event": "ml_connected"}',
        "INFO:     Uvicorn running on http://0.0.0.0:8001",
        "GET /health 200",
    ):
        assert not pattern.search(clean), f"log scan must not flag a normal line: {clean!r}"
    loop = re.search(r'for\s+s\s+in\s+"\$\{SERVICES\[@\]\}"\s*;\s*do(.*?)\bdone\b', main_body(vs_text), re.S)
    assert loop and re.search(r"\bdocker\s+logs\b", loop.group(1)), "every service's logs must be scanned"


def test_verify_stack_smoke_readings_default_at_least_301(vs_text):
    assert int(bash_default(vs_text, "SMOKE_READINGS")) >= 301, "the ML needs > 300 readings to predict"
    smoke = bash_function(vs_text, "smoke")
    assert re.search(r'-e\s+SMOKE_READINGS="\$SMOKE_READINGS"', smoke), "SMOKE_READINGS must reach the client"
    in_backend = (
        rf"(\bdc_exec|{COMPOSE}\s+exec)\s+-T\b[^\n]*\bbackend\s+python\s+-\s[^\n]*<\s*scripts/smoke_ws\.py"
    )
    assert re.search(in_backend, smoke), "the smoke client must run inside the backend container from stdin"


def test_verify_stack_calls_only_phases_the_client_knows(vs_text):
    used = set(re.findall(r"^\s*(?:if\s+)?smoke\s+\d+\s+(\w+)", vs_text, re.M))
    assert used == PHASES, f"verify_stack.sh must drive every smoke phase, uses {sorted(used)}"


def code_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def test_verify_stack_uses_docker_compose_v2_only(vs_text):
    hits = [line.strip() for line in code_lines(vs_text) if re.search(r"\bdocker-compose\b", line)]
    assert not hits, f"use `docker compose` (v2 / podman-compose provider), never `docker-compose`: {hits}"


def test_verify_stack_exec_calls_are_bounded_by_timeout(vs_text):
    """Every `docker compose exec` (smoke client, frontend probe) is killed after EXEC_TIMEOUT."""
    assert int(bash_default(vs_text, "EXEC_TIMEOUT")) > 0
    exec_lines = [
        line.strip() for line in code_lines(vs_text) if re.search(r"(\bdc|docker\s+compose)\s+exec\b", line)
    ]
    assert exec_lines, "no docker compose exec found (smoke client runs in the backend container)"
    for line in exec_lines:
        assert re.search(r"\btimeout\b", line) and "EXEC_TIMEOUT" in line, f"exec without timeout: {line}"
    users = [line for line in code_lines(vs_text) if re.search(r"\bdc_exec\s+-T\b", line)]
    assert len(users) >= 2, "smoke client and frontend probe must both go through the bounded exec"


VALIDATION_RE = re.compile(r"^if\b[^\n]*\$SMOKE_READINGS[^\n]*\n.*?^fi[ \t]*$", re.S | re.M)


def test_verify_stack_validates_smoke_readings_before_touching_the_stack(vs_text):
    m = VALIDATION_RE.search(vs_text)
    assert m, "verify_stack.sh must validate SMOKE_READINGS (integer 301..1000) up front"
    assert re.search(r"\bexit\s+2\b", m.group(0)), "an invalid SMOKE_READINGS is a usage error (exit 2)"
    for marker in ("trap cleanup EXIT", "LOG_DIR="):
        assert m.start() < vs_text.index(marker), f"validation must run before `{marker}` (no down -v)"


def run_bash(script: str, env: dict | None = None, cwd: Path = ROOT) -> subprocess.CompletedProcess:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not installed")
    return subprocess.run(
        [bash, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=cwd,
        env={**os.environ, **(env or {})},
    )


@pytest.mark.parametrize(
    "value, valid",
    [
        ("301", True),
        ("330", True),
        ("1000", True),
        ("300", False),
        ("1001", False),
        ("abc", False),
        ("-5", False),
    ],
)
def test_smoke_readings_validation_block(vs_text, value, valid):
    """Runs ONLY the extracted `if ... SMOKE_READINGS ... fi` block (no docker, no stack)."""
    block = VALIDATION_RE.search(vs_text).group(0)
    result = run_bash(f'SMOKE_READINGS="$V"\n{block}\necho VALID', {"V": value})
    if valid:
        assert result.returncode == 0 and "VALID" in result.stdout, result.stderr
    else:
        assert result.returncode == 2 and "VALID" not in result.stdout
        assert "SMOKE_READINGS" in result.stderr, "the usage error must name the variable"


def bash_function_full(text: str, name: str) -> str:
    return f"{name}() {{{bash_function(text, name)}}}\n"


def run_smoke_function(vs_text, tmp_path, out: str, rc: int, phase: str = "main") -> dict:
    """Run verify_stack.sh's record() + smoke() with a stub dc_exec printing `out` and returning `rc`."""
    script = "\n".join(
        [
            "set -uo pipefail",
            'LOG_DIR="$TEST_LOG_DIR"; RESULTS=(); FAILED=0; SMOKE_LAST_DETAIL=""',
            "SMOKE_READINGS=330; EXEC_TIMEOUT=600",
            bash_function_full(vs_text, "record"),
            bash_function_full(vs_text, "smoke"),
            'dc_exec() { cat >/dev/null; printf "%s" "$STUB_OUT"; return "$STUB_RC"; }',
            f"smoke 5 {phase}; rc=$?",
            'printf "RC=%s\\nFAILED=%s\\nLAST=%s\\n" "$rc" "$FAILED" "$SMOKE_LAST_DETAIL"',
            'for r in "${RESULTS[@]}"; do printf "ROW=%s\\n" "$r"; done',
        ]
    )
    result = run_bash(script, {"STUB_OUT": out, "STUB_RC": str(rc), "TEST_LOG_DIR": str(tmp_path)})
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    tagged = (line.partition("=") for line in lines if line.startswith(("RC=", "FAILED=", "LAST=")))
    value = {k: v for k, _, v in tagged}
    rows_ = [line[4:] for line in lines if line.startswith("ROW=")]
    return {
        "rc": int(value["RC"]),
        "failed": value["FAILED"] == "1",
        "last": value["LAST"],
        "fails": [r for r in rows_ if r.startswith("FAIL|")],
        "passes": [r for r in rows_ if r.startswith("PASS|")],
    }


def emitted(smoke_module, capsys, *results) -> str:
    for check, ok, detail in results:
        smoke_module.emit(check, ok, detail)
    return capsys.readouterr().out


def test_smoke_fn_all_pass_rc0_is_pass(vs_text, tmp_path, smoke, capsys):
    out = emitted(
        smoke, capsys, ("a", True, 'say "hi"'), ("persisted counts before restart", True, "crew=3 history=9")
    )
    r = run_smoke_function(vs_text, tmp_path, out, 0)
    assert (r["rc"], r["failed"], len(r["passes"]), r["fails"]) == (0, False, 2, [])
    assert r["last"] == "crew=3 history=9"


@pytest.mark.parametrize("rc", [1, 2, 124, 137])
def test_smoke_fn_nonzero_exit_with_only_pass_rows_is_a_fail_row(vs_text, tmp_path, smoke, capsys, rc):
    """Reviewer R1: a client that crashed / was killed after printing PASS rows must not pass silently."""
    out = emitted(smoke, capsys, ("a", True, "ok"))
    r = run_smoke_function(vs_text, tmp_path, out, rc)
    assert r["failed"] and r["fails"], f"rc={rc} with only PASS rows must add a FAIL row: {r}"
    assert r["rc"] != 0


def test_smoke_fn_timeout_is_explained(vs_text, tmp_path, smoke, capsys):
    out = emitted(smoke, capsys, ("a", True, "ok"))
    r = run_smoke_function(vs_text, tmp_path, out, 124)
    assert any("124" in row or "timeout" in row.lower() for row in r["fails"]), r["fails"]


def test_smoke_fn_fail_row_is_reported(vs_text, tmp_path, smoke, capsys):
    out = emitted(smoke, capsys, ("a", True, "ok"), ("b", False, "broken"))
    r = run_smoke_function(vs_text, tmp_path, out, 1)
    assert r["failed"] and r["rc"] != 0
    assert any(row.startswith("FAIL|5 b|") for row in r["fails"]), r["fails"]


@pytest.mark.parametrize("out, rc", [("", 0), ("", 1), ("Traceback (most recent call last):\n  boom\n", 0)])
def test_smoke_fn_no_result_lines_is_a_fail(vs_text, tmp_path, out, rc):
    r = run_smoke_function(vs_text, tmp_path, out, rc)
    assert r["failed"] and r["fails"] and r["rc"] != 0, r


def log_scan_loop(vs_text: str) -> str:
    start = re.search(r'^step\s+"8\.', vs_text, re.M)
    assert start, 'step "8. ..." not found'
    end = re.search(r"^done[ \t]*$", vs_text[start.end() :], re.M)
    assert end, "end of the step 8 loop not found"
    return vs_text[start.start() : start.end() + end.end()]


def test_log_scan_fails_on_docker_logs_error_and_empty_backend_log_static(vs_text):
    """Reviewer R2 (static): rc != 0 of `docker logs` and an empty backend log are FAIL rows."""
    loop = log_scan_loop(vs_text)
    assert re.search(r"docker\s+logs\b", loop)
    assert re.search(r'(\$\?|"\$rc"\s*(!=|-ne)\s*0)', loop), "the exit code of docker logs must be checked"
    assert re.search(r"\bbackend\b", loop), "the empty-log check must cover the backend"


def run_log_scan(vs_text, tmp_path, logs: dict, rcs: dict | None = None) -> dict:
    """Run the extracted step 8 loop with stub docker/timeout/container_of (no docker, no stack)."""
    stub = "\n".join(
        [
            "set -uo pipefail",
            'LOG_DIR="$TEST_LOG_DIR"; RESULTS=(); FAILED=0',
            "SERVICES=(vitals_ml backend frontend)",
            f"LOG_PATTERN='{single_quoted(vs_text, 'LOG_PATTERN')}'",
            bash_function_full(vs_text, "record"),
            "step() { :; }",
            'container_of() { echo "id-$1"; }',
            'timeout() { while [[ ${1:-} == -* ]]; do shift 2; done; shift; "$@"; }',
            # `docker logs <id>`: the container id is the last argument ("id-<service>").
            'docker() { local s="${*: -1}"; s="${s#id-}"; local l="LOGS_$s" c="RC_$s"; '
            'printf "%s" "${!l-}"; return "${!c:-0}"; }',
            log_scan_loop(vs_text),
            'printf "FAILED=%s\\n" "$FAILED"',
            'for r in "${RESULTS[@]}"; do printf "ROW=%s\\n" "$r"; done',
        ]
    )
    env = {"TEST_LOG_DIR": str(tmp_path)}
    env.update({f"LOGS_{k}": v for k, v in logs.items()})
    env.update({f"RC_{k}": str(v) for k, v in (rcs or {}).items()})
    result = run_bash(stub, env)
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    return {
        "failed": "FAILED=1" in out,
        "fails": [line[4:] for line in out if line.startswith("ROW=FAIL|")],
        "passes": [line[4:] for line in out if line.startswith("ROW=PASS|")],
    }


CLEAN = {
    "vitals_ml": "INFO model loaded\n",
    "backend": '{"level": "INFO", "event": "ml_connected"}\nINFO: Uvicorn running\n',
    "frontend": "nginx started\n",
}


def test_log_scan_clean_logs_pass(vs_text, tmp_path):
    r = run_log_scan(vs_text, tmp_path, CLEAN)
    assert not r["failed"] and len(r["passes"]) == 3, r


def test_log_scan_traceback_fails(vs_text, tmp_path):
    logs = {**CLEAN, "frontend": "x\nTraceback (most recent call last):\n  File ...\n"}
    r = run_log_scan(vs_text, tmp_path, logs)
    assert r["failed"] and any("frontend" in f for f in r["fails"]), r


@pytest.mark.parametrize("service", ["vitals_ml", "backend", "frontend"])
def test_log_scan_docker_logs_failure_fails(vs_text, tmp_path, service):
    """R2: `docker logs` failing (e.g. container gone) must not count as "no Traceback"."""
    r = run_log_scan(vs_text, tmp_path, CLEAN, {service: 1})
    assert r["failed"] and any(service in f for f in r["fails"]), r


def test_log_scan_empty_backend_log_fails(vs_text, tmp_path):
    """R2: the backend always logs; an empty log means nothing was scanned."""
    r = run_log_scan(vs_text, tmp_path, {**CLEAN, "backend": ""})
    assert r["failed"] and any("backend" in f for f in r["fails"]), r


@pytest.mark.parametrize("path", [VERIFY_STACK, SMOKE], ids=["verify_stack.sh", "smoke_ws.py"])
def test_scripts_have_no_hardcoded_secrets(path):
    text = read(path)
    hits = [
        f"{i}: {line.strip()}" for i, line in enumerate(text.splitlines(), 1) if HARDCODED_SECRET.search(line)
    ]
    assert not hits, "secret-looking literal values in the script:\n" + "\n".join(hits)
    assert "ML_TOKEN" not in text and "x-ml-token" not in text.lower(), (
        "the stack scripts never need the ML token (internal link only)"
    )


@pytest.mark.parametrize("path", [VERIFY_STACK, SMOKE], ids=["verify_stack.sh", "smoke_ws.py"])
def test_scripts_have_no_ml_worker_or_autogluon_references(path):
    hits = [f"{i}: {line.strip()}" for i, line in enumerate(read(path).splitlines(), 1) if STALE.search(line)]
    assert not hits, "stale ml_worker/AutoGluon references (H1, D7):\n" + "\n".join(hits)


# ============================================================================= smoke_ws.py: loading


def _refuse_connect(*_a, **_k):
    raise AssertionError("the test did not patch smoke.connect (no real websocket allowed)")


def stub_websockets(monkeypatch) -> None:
    """Put a fake `websockets.sync.client` in sys.modules: the import works without the package and no
    real socket can ever be opened (tests that need one patch `smoke.connect` with FakeWS)."""
    pkg = types.ModuleType("websockets")
    sync = types.ModuleType("websockets.sync")
    client = types.ModuleType("websockets.sync.client")
    client.connect = _refuse_connect
    pkg.sync, sync.client = sync, client
    monkeypatch.setitem(sys.modules, "websockets", pkg)
    monkeypatch.setitem(sys.modules, "websockets.sync", sync)
    monkeypatch.setitem(sys.modules, "websockets.sync.client", client)


def load_smoke(monkeypatch, **env):
    """Fresh smoke_ws module (module-level FAILED reset) with a controlled environment."""
    for name in SMOKE_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    stub_websockets(monkeypatch)
    spec = importlib.util.spec_from_file_location("smoke_ws_under_test", SMOKE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def smoke(monkeypatch):
    return load_smoke(monkeypatch)


def rows(capsys) -> list[dict]:
    out = capsys.readouterr().out
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def test_smoke_compiles_and_defines_the_phases():
    tree = ast.parse(read(SMOKE), filename=str(SMOKE))
    functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    expected = {
        "main",
        "emit",
        "http",
        "phase_rest_basics",
        "phase_prediction",
        "phase_errors",
        "phase_wait_mode",
        "phase_safe",
        "phase_counts",
        "phase_after_restart",
    }
    assert expected <= functions, f"missing functions: {sorted(expected - functions)}"
    guard = [
        node
        for node in tree.body
        if isinstance(node, ast.If)
        and {"__main__", "__name__"} <= set(re.findall(r"__\w+__", ast.unparse(node.test)))
    ]
    assert guard, 'smoke_ws.py must only run main() under `if __name__ == "__main__"`'


def test_smoke_module_level_has_no_side_effects():
    """Only imports, constants, defs and the __main__ guard at module level (import-safe, no network)."""
    tree = ast.parse(read(SMOKE))
    allowed = (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.ClassDef, ast.Assign, ast.AnnAssign, ast.If)
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue  # docstring
        assert isinstance(node, allowed), f"unexpected module-level statement: {ast.unparse(node)[:80]}"
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            calls = {
                ast.unparse(c.func) for c in ast.walk(node.value) if isinstance(c, ast.Call)
            }  # only environment reads, int/min/max and regex compilation are allowed
            allowed_calls = {"os.environ.get", "int", "min", "max", "re.compile"}
            assert calls <= allowed_calls, f"module-level call(s) {calls}"


def test_smoke_import_does_not_touch_the_network(monkeypatch, capsys):
    def no_network(*_a, **_k):
        raise AssertionError("network used at import time")

    monkeypatch.setattr("urllib.request.urlopen", no_network)
    module = load_smoke(monkeypatch)
    assert module.FAILED is False
    assert module.connect is _refuse_connect, "smoke_ws must use websockets.sync.client.connect"
    assert capsys.readouterr().out == "", "import must not print result lines"


def test_smoke_only_needs_stdlib_and_websockets():
    """It runs inside the backend image with `python -` (no app package, no third-party extras)."""
    tree = ast.parse(read(SMOKE))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    third_party = roots - set(sys.stdlib_module_names) - {"__future__"}
    assert third_party <= {"websockets"}, f"smoke_ws.py imports {sorted(third_party)}"


@pytest.mark.parametrize(
    "value, expected",
    [(None, 330), ("10", 301), ("301", 301), ("500", 500), ("1000", 1000), ("5000", 1000)],
)
def test_smoke_readings_clamped_to_301_1000(monkeypatch, value, expected):
    """> 300 readings for the ML warm-up; <= 1000 because history is read back with limit=1000."""
    env = {} if value is None else {"SMOKE_READINGS": value}
    assert load_smoke(monkeypatch, **env).N_READINGS == expected


def test_smoke_default_endpoints_are_in_container_and_through_frontend(smoke):
    assert smoke.API == "http://127.0.0.1:8001"
    assert smoke.INGEST_WS == "ws://127.0.0.1:8001/ws/vitals"
    assert smoke.DASHBOARD_WS == "ws://frontend:8080/ws/dashboard", "dashboard must go through nginx"


def test_smoke_endpoint_env_overrides(monkeypatch):
    module = load_smoke(
        monkeypatch,
        SMOKE_API="http://x:1",
        SMOKE_INGEST_WS="ws://x:1/ws/vitals",
        SMOKE_DASHBOARD_WS="ws://y:2/ws/dashboard",
    )
    assert (module.API, module.INGEST_WS, module.DASHBOARD_WS) == (
        "http://x:1",
        "ws://x:1/ws/vitals",
        "ws://y:2/ws/dashboard",
    )


# ============================================================================= smoke_ws.py: output format


def test_emit_prints_one_json_line_with_check_status_detail(smoke, capsys):
    assert smoke.emit("a check", True, "fine") is True
    assert smoke.FAILED is False
    assert smoke.emit("b check", False) is False
    assert smoke.FAILED is True
    out = capsys.readouterr().out.splitlines()
    assert [json.loads(line) for line in out] == [
        {"check": "a check", "status": "PASS", "detail": "fine"},
        {"check": "b check", "status": "FAIL", "detail": ""},
    ]
    assert list(json.loads(out[0])) == ["check", "status", "detail"], "key order is parsed by verify_stack.sh"


def test_emit_pass_after_fail_keeps_failed(smoke):
    smoke.emit("x", False)
    smoke.emit("y", True)
    assert smoke.FAILED is True


@pytest.mark.parametrize(
    "check, ok, detail",
    [
        ("REST GET /api/v1/crew/{id}/latest 200 (schema)", True, "ts=1731672000000"),
        ("ws invalid JSON -> error invalid_json", False, "{'type': 'error', 'msg': \"quoted\"}"),
        ("ML down: reading still acked (source news2)", True, "level=0 · fuente"),
        ("persisted counts before restart", True, "crew=3 history=330"),
        ("multi", False, "line1\nline2 | pipe"),
    ],
)
def test_emit_lines_match_the_verify_stack_parser(smoke, capsys, vs_text, check, ok, detail):
    """verify_stack.sh's own regex (smoke(), `local re=`) must parse every line the client prints."""
    parser = re.compile(single_quoted(bash_function(vs_text, "smoke"), "local re"))
    smoke.emit(check, ok, detail)
    (line,) = capsys.readouterr().out.splitlines()
    m = parser.match(line)
    assert m, f"verify_stack.sh cannot parse: {line}"
    assert m.group(1) == check
    assert m.group(2) == ("PASS" if ok else "FAIL")
    # verify_stack.sh only unescapes \" ; other JSON escapes stay visible in the summary (by design).
    assert m.group(3).replace('\\"', '"') == json.dumps(detail)[1:-1].replace('\\"', '"')


def test_emit_check_names_contain_no_pipe():
    """RESULTS rows are split on `|` in summary(); the check name is the middle field."""
    tree = ast.parse(read(SMOKE))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "emit":
            first = node.args[0]
            parts = first.values if isinstance(first, ast.JoinedStr) else [first]
            names.extend(p.value for p in parts if isinstance(p, ast.Constant) and isinstance(p.value, str))
    assert names, "no emit() calls found"
    assert not [n for n in names if "|" in n]


def test_counts_detail_matches_the_verify_stack_regex(smoke, capsys, vs_text, monkeypatch):
    responses = {
        "/api/v1/crew": (200, [{}, {}, {}]),
        f"/api/v1/crew/{smoke.ML_ID}/history?limit=1000": (200, [{}] * 330),
    }
    monkeypatch.setattr(smoke, "http", lambda method, path, body=None: responses[path])
    smoke.phase_counts()
    (row,) = rows(capsys)
    assert row["status"] == "PASS"
    m = re.search(r"\[\[\s*\$SMOKE_LAST_DETAIL\s*=~\s*(.+?)\s*\]\]", vs_text)
    assert m, "verify_stack.sh must parse the counts detail with [[ $SMOKE_LAST_DETAIL =~ ... ]]"
    counts = re.search(m.group(1).replace("\\ ", " "), row["detail"])
    assert counts and counts.groups() == ("3", "330")


# ============================================================================= smoke_ws.py: http helper


class FakeResponse:
    def __init__(self, status: int, raw: bytes):
        self.status, self._raw = status, raw

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_http_sends_json_and_parses_json(smoke, monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout):
        seen.update(url=req.full_url, method=req.get_method(), data=req.data)
        seen.update(ctype=req.get_header("Content-type"), timeout=timeout)
        return FakeResponse(200, b'{"ok": true}')

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)
    assert smoke.http("PUT", "/api/v1/crew/A/baseline", {"hr": 70}) == (200, {"ok": True})
    assert seen["url"] == smoke.API + "/api/v1/crew/A/baseline"
    assert seen["method"] == "PUT"
    assert json.loads(seen["data"]) == {"hr": 70}
    assert seen["ctype"] == "application/json"
    assert seen["timeout"] and seen["timeout"] <= 30


def test_http_get_has_no_body(smoke, monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout):
        seen.update(data=req.data, ctype=req.get_header("Content-type"))
        return FakeResponse(200, b"")

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)
    assert smoke.http("GET", "/health") == (200, None), "an empty body must parse as None"
    assert seen == {"data": None, "ctype": None}


def test_http_returns_error_status_and_body(smoke, monkeypatch):
    body = b'{"error": {"code": "not_found", "message": "x", "details": null}}'

    def fake_urlopen(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(body))

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)
    status, parsed = smoke.http("GET", "/api/v1/crew/X/latest")
    assert status == 404 and parsed["error"]["code"] == "not_found"


def test_http_non_json_body_is_returned_as_text(smoke, monkeypatch):
    monkeypatch.setattr(smoke.urllib.request, "urlopen", lambda req, timeout: FakeResponse(502, b"<html>bad"))
    assert smoke.http("GET", "/ready") == (502, "<html>bad")


# ============================================================================= smoke_ws.py: schema checks
# Valid fixtures are built and validated with app/schemas.py, so a check that rejects them is out of
# contract (and a check that accepts a broken variant is too lax).


def literal_values(alias) -> tuple:
    return typing.get_args(alias)


def test_smoke_enums_match_the_contract(smoke):
    assert smoke.VITALS == schemas.VITAL_NAMES
    assert smoke.LEVEL_NAMES == schemas.LEVEL_NAMES
    assert smoke.TRIAGE == schemas.TRIAGE_COLOURS
    assert set(smoke.STATUSES) == set(literal_values(schemas.MlStatus))
    assert smoke.ML_KEYS == set(schemas.DashboardMl.model_fields)


def test_smoke_ml_keys_equal_openapi_dashboard_ml_required(smoke):
    spec = yaml.safe_load(read(ROOT / "docs" / "api" / "openapi.yaml"))
    required = spec["components"]["schemas"]["DashboardMl"]["required"]
    assert smoke.ML_KEYS == set(required), "smoke_ws ML_KEYS must equal openapi DashboardMl.required"


def test_smoke_level_names_equal_conventions_section_5(smoke):
    text = read(ROOT / "docs" / "conventions" / "CONVENTIONS.md")
    m = re.search(r"^## 5\..*?(?=^## |\Z)", text, re.S | re.M)
    assert m, "CONVENTIONS.md §5 not found"
    labels = re.findall(r'^-\s*"([^"]+)"', m.group(0), re.M)
    assert tuple(labels) == smoke.LEVEL_NAMES, f"CONV §5 levels {labels} != smoke_ws {smoke.LEVEL_NAMES}"


def ws_doc_example(title: str) -> dict:
    """First ```json block after `**<title>**` in docs/api/websockets.md §1.2."""
    text = read(ROOT / "docs" / "api" / "websockets.md")
    section = re.search(r"^### 1\.2.*?(?=^#{2,3} )", text, re.S | re.M)
    assert section, "websockets.md §1.2 not found"
    m = re.search(rf"\*\*{title}\*\*.*?```json\s*(.*?)```", section.group(0), re.S)
    assert m, f"websockets.md §1.2: no JSON example after **{title}**"
    return json.loads(m.group(1))


def test_check_ack_key_set_equals_websockets_doc(smoke):
    doc = ws_doc_example("Ack")
    assert smoke.check_ack(doc, doc["msg_id"], doc["astronaut_id"]) == "", "the doc example must pass"
    for key in doc:  # every documented key is required
        broken = {k: v for k, v in doc.items() if k != key}
        assert smoke.check_ack(broken, doc["msg_id"], doc["astronaut_id"]) != "", f"missing {key} accepted"
    assert smoke.check_ack({**doc, "extra": 1}, doc["msg_id"], doc["astronaut_id"]) != "", "extra key"
    assert set(doc) == set(schemas.AckMessage.model_fields)


def test_error_key_sets_equal_websockets_doc(smoke):
    doc = ws_doc_example("Error")
    assert set(doc) == {"type", "msg_id", "error"} == set(schemas.WsErrorMessage.model_fields)
    code = doc["error"]["code"]
    assert smoke.check_error_body({"error": doc["error"]}, code) == ""
    for key in doc["error"]:
        broken = {k: v for k, v in doc["error"].items() if k != key}
        assert smoke.check_error_body({"error": broken}, code) != "", f"error without {key} accepted"
    assert smoke.check_error_body({"error": {**doc["error"], "x": 1}}, code) != ""


# Real backend output (pure functions of app/services) must pass the smoke checks: a check stricter than
# the backend would make verify_stack.sh fail on a correct stack.
REAL_VITALS = [
    {"hr": 72.0, "spo2": 98.0, "sbp": 118.0, "resp": 14.0, "temp": 36.7},
    {"hr": 135.0, "spo2": 89.0, "sbp": 88.0, "resp": 26.0, "temp": 39.5},
    {"hr": 72.0},
    {"spo2": 97.0, "temp": 36.6},
]
REAL_REPLIES = [
    (None, False),
    (None, True),
    ({"type": "warming_up"}, True),
    (
        {
            "type": "prediction",
            "model_version": "gru_v1",
            "delta": {"confidence": 0.914},
            "zone": {"level": 1, "recommended_source": "ml", "per_vital": {"hr": "watch"}},
        },
        True,
    ),
    ({"type": "prediction", "zone": {"level": 0, "recommended_source": "deterministic"}}, True),
]


@pytest.mark.parametrize("vitals", REAL_VITALS, ids=["normal", "abnormal", "hr-only", "two"])
@pytest.mark.parametrize("reply, connected", REAL_REPLIES, ids=["safe", "unavail", "warm", "pred", "lowconf"])
def test_check_dashboard_accepts_real_backend_messages(smoke, vitals, reply, connected):
    scored = news2.score(vitals)
    result = triage.triage(vitals, scored, reply, connected=connected, pong_model_version="gru_v1")
    msg = frontend_mapper.to_dashboard("A-01", 1731672000.0, vitals, result, name="Ares")
    assert smoke.check_dashboard(msg) == "", msg


def test_check_dashboard_accepts_carried_forward_news2_vitals(smoke):
    """D19: a carried-forward vital is scored in news2.per_vital but absent from vitals and flags."""
    present = {"hr": 72.0}
    scored = news2.score({"hr": 72.0, "spo2": 91.0})
    result = triage.triage(present, scored, None, connected=False, pong_model_version=None)
    msg = frontend_mapper.to_dashboard("A-01", 1731672000.0, present, result)
    assert "spo2" in msg["ml"]["news2"]["per_vital"] and "spo2" not in msg["vitals"]
    assert smoke.check_dashboard(msg) == ""


def test_smoke_baseline_is_a_valid_baseline_in(smoke):
    schemas.BaselineIn.model_validate(smoke.BASELINE)
    assert set(smoke.BASELINE) == set(schemas.VITAL_NAMES)


@pytest.mark.parametrize("i", [0, 1, 150, 329, 1000])
def test_smoke_reading_is_a_valid_ingest_message(smoke, i):
    msg = smoke.reading("SMOKE-ML", i, 1731672000.0 + i, f"smoke-{i:04d}")
    parsed = schemas.IngestMessage.model_validate(msg)
    assert parsed.astronaut_id == "SMOKE-ML" and parsed.msg_id == f"smoke-{i:04d}"
    assert set(msg["vitals"]) == set(schemas.VITAL_NAMES)
    assert msg == smoke.reading("SMOKE-ML", i, 1731672000.0 + i, f"smoke-{i:04d}"), "must be deterministic"


@pytest.mark.parametrize("name", ["ML_ID", "ERR_ID", "SAFE_ID", "RESTART_ID"])
def test_smoke_astronaut_ids_match_the_id_pattern(smoke, name):
    assert re.fullmatch(schemas.ID_PATTERN, getattr(smoke, name))


def test_is_num(smoke):
    assert smoke._is_num(1) and smoke._is_num(1.5) and smoke._is_num(-0.0)
    assert not smoke._is_num(True) and not smoke._is_num("1") and not smoke._is_num(None)


def test_keys_helper(smoke):
    assert smoke._keys({"a": 1}, {"a"}) == ""
    assert smoke._keys({"a": 1, "b": 2}, {"a"}, {"a", "b"}) == ""
    assert "missing" in smoke._keys({}, {"a"})
    assert "unexpected" in smoke._keys({"a": 1, "z": 0}, {"a"})
    assert "not an object" in smoke._keys([1], {"a"})


# ---- error body


def error_body(code: str, details=None) -> dict:
    body = schemas.ErrorBody(code=code, message="m", details=details)
    return schemas.ErrorResponse(error=body).model_dump()


def test_check_error_body_valid(smoke):
    assert smoke.check_error_body(error_body("invalid_id"), "invalid_id") == ""
    assert smoke.check_error_body(error_body("validation_error", [{"loc": ["hr"]}]), "validation_error") == ""


@pytest.mark.parametrize(
    "body",
    [
        None,
        {"detail": "Not Found"},  # FastAPI default body = not the standard error model
        {"error": {"code": "invalid_id", "message": "m"}},  # details missing
        {"error": {"code": "invalid_id", "message": "m", "details": None, "extra": 1}},
        {"error": {"code": "other", "message": "m", "details": None}},
        {"error": {"code": "invalid_id", "message": 5, "details": None}},
        {"error": {"code": "invalid_id", "message": "m", "details": None}, "x": 1},
    ],
)
def test_check_error_body_rejects(smoke, body):
    assert smoke.check_error_body(body, "invalid_id") != ""


# ---- ready


def ready(mode: str, ml: str, model_version) -> dict:
    return schemas.Ready(
        mode=mode, checks=schemas.ReadyChecks(db="ok", ml=ml), model_version=model_version
    ).model_dump()


def test_check_ready_valid(smoke):
    assert smoke.check_ready(ready("ml", "ok", "gru_v1"), "ml") == ""
    assert smoke.check_ready(ready("safe", "unavailable", None), "safe") == ""


@pytest.mark.parametrize(
    "body, mode",
    [
        (ready("safe", "unavailable", None), "ml"),
        (ready("ml", "ok", "gru_v1"), "safe"),
        (ready("ml", "ok", None), "ml"),  # ml mode must report the model version
        (ready("ml", "unavailable", "gru_v1"), "ml"),
        (ready("safe", "ok", None), "safe"),
        ({**ready("ml", "ok", "gru_v1"), "status": "degraded"}, "ml"),
        ({**ready("ml", "ok", "gru_v1"), "checks": {"db": "error", "ml": "ok"}}, "ml"),
        ({**ready("ml", "ok", "gru_v1"), "checks": {"db": "ok"}}, "ml"),
        ({"status": "ok", "mode": "ml", "checks": {"db": "ok", "ml": "ok"}}, "ml"),
        ("Service Unavailable", "ml"),
    ],
)
def test_check_ready_rejects(smoke, body, mode):
    assert smoke.check_ready(body, mode) != ""


# ---- crew member / baseline


def test_check_crew_member(smoke):
    ok = schemas.CrewMember(astronaut_id="A-01", name="Ares", last_seen=1731672000000).model_dump()
    assert smoke.check_crew_member(ok) == ""
    assert smoke.check_crew_member({**ok, "last_seen": None}) == ""
    assert smoke.check_crew_member({**ok, "last_seen": 1.5}) != ""
    assert smoke.check_crew_member({**ok, "last_seen": True}) != ""
    assert smoke.check_crew_member({**ok, "astronaut_id": "bad id!"}) != "", "id pattern"
    assert smoke.check_crew_member({**ok, "astronaut_id": "x" * 65}) != "", "id pattern max 64"
    assert smoke.check_crew_member({**ok, "name": None}) != ""
    assert smoke.check_crew_member({**ok, "extra": 1}) != ""
    assert smoke.check_crew_member({"astronaut_id": "A"}) != ""


def test_check_baseline_out(smoke):
    ok = schemas.BaselineOut(
        astronaut_id="SMOKE-ML", baseline=smoke.BASELINE, updated_at=1731672000000, applied_to_ml=False
    ).model_dump()
    assert smoke.check_baseline_out(ok, "SMOKE-ML") == ""
    assert smoke.check_baseline_out(ok, "OTHER") != ""
    assert smoke.check_baseline_out({**ok, "baseline": {**smoke.BASELINE, "hr": 71.0}}, "SMOKE-ML") != ""
    assert smoke.check_baseline_out({**ok, "applied_to_ml": "yes"}, "SMOKE-ML") != ""
    assert smoke.check_baseline_out({**ok, "updated_at": "now"}, "SMOKE-ML") != ""
    assert smoke.check_baseline_out({k: v for k, v in ok.items() if k != "applied_to_ml"}, "SMOKE-ML") != ""


# ---- dashboard message


FULL_FLAGS = {"hr": "amber", "spo2": "green", "sbp": "green", "resp": "green", "temp": "green"}
FULL_NEWS2 = {"total": 1, "per_vital": {"hr": 1, "spo2": 0, "sbp": 0, "resp": 0, "temp": 0}}


def dashboard(
    level: int = 0, source: str = "ml", status: str = "prediction", mode: str = "ml", **ml_over
) -> dict:
    """Contract-valid dashboard message (all five vitals present). prob is null unless source is ml."""
    ml = {
        "triage": schemas.TRIAGE_COLOURS[level],
        "label": schemas.LEVEL_NAMES[level],
        "prob": 0.83 if source == "ml" else None,
        "flags": dict(FULL_FLAGS),
        "level": level,
        "level_name": schemas.LEVEL_NAMES[level],
        "source": source,
        "mode": mode,
        "status": status,
        "model_version": "gru_v1",
        "news2": json.loads(json.dumps(FULL_NEWS2)),
        "shock_index": 0.61,
        **ml_over,
    }
    msg = {
        "astronaut_id": "A-01",
        "name": "Ares",
        "ts": 1731672000000,
        "vitals": {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7},
        "ml": ml,
    }
    schemas.DashboardMessage.model_validate(msg)  # fixture must be contract-valid
    return msg


@pytest.mark.parametrize(
    "msg",
    [
        dashboard(),
        dashboard(level=2, source="news2", status="warming_up", model_version=None),
        dashboard(level=1, source="news2", status="unavailable", mode="safe", shock_index=None),
        dashboard(source="news2", status="low_confidence"),
        dashboard(prob=None),  # gate passed but no confidence in the reply
        dashboard(prob=0),
        dashboard(prob=1),
    ],
    ids=["ml-prediction", "warming-up", "safe-mode", "low-confidence", "prob-null", "prob-0", "prob-1"],
)
def test_check_dashboard_accepts_contract_messages(smoke, msg):
    assert smoke.check_dashboard(msg) == ""


def test_check_dashboard_accepts_missing_vitals(smoke):
    """Missing vitals are omitted; flags follow the present vitals; news2 may still score carried ones."""
    msg = dashboard(flags={"hr": "green"})
    msg["vitals"] = {"hr": 72}
    assert smoke.check_dashboard(msg) == ""
    msg["ml"]["news2"] = {"total": 0, "per_vital": {"hr": 0}}
    assert smoke.check_dashboard(msg) == ""


def _mutate(path: str, value):
    msg = dashboard()
    target = msg
    *parents, last = path.split(".")
    for key in parents:
        target = target[key]
    if value is KeyError:
        del target[last]
    else:
        target[last] = value
    return msg


@pytest.mark.parametrize(
    "path, value",
    [
        ("astronaut_id", "bad id!"),  # id pattern
        ("astronaut_id", 7),
        ("astronaut_id", KeyError),
        ("name", None),
        ("ts", 1.5),
        ("ts", True),
        ("ts", "1731672000000"),
        ("ml", KeyError),
        ("extra", 1),
        ("vitals", None),
        ("vitals.rr", 14),  # legacy key (H2)
        ("vitals.hr", True),
        ("vitals.hr", "72"),
        ("vitals.hr", None),
        ("ml.level", 3),
        ("ml.level", True),
        ("ml.level", "0"),
        ("ml.triage", "red"),  # inconsistent with level 0
        ("ml.label", "Vigilancia"),
        ("ml.level_name", "Vigilancia"),
        ("ml.source", "contextual"),
        ("ml.mode", "degraded"),
        ("ml.status", "ok"),
        ("ml.status", "warming_up"),  # source ml requires status prediction
        ("ml.prob", "0.8"),
        ("ml.prob", 1.5),
        ("ml.prob", -0.1),
        ("ml.flags", {**FULL_FLAGS, "hr": "yellow"}),
        ("ml.flags", ["hr"]),
        ("ml.flags", {"hr": "amber"}),  # flags must cover every present vital
        ("ml.flags", {**FULL_FLAGS, "rr": "green"}),
        ("ml.news2", {"total": 1.5, "per_vital": FULL_NEWS2["per_vital"]}),
        ("ml.news2", {"total": 1}),
        ("ml.news2", {**FULL_NEWS2, "extra": 1}),
        ("ml.news2.total", 2),  # != sum(per_vital)
        ("ml.news2.total", -1),
        ("ml.news2.total", True),
        ("ml.news2.per_vital", {"hr": 1}),  # present vitals not scored
        ("ml.news2.per_vital", [1, 0]),
        ("ml.news2.per_vital.rr", 0),
        ("ml.news2.per_vital.hr", 4),
        ("ml.news2.per_vital.hr", -1),
        ("ml.news2.per_vital.hr", 1.0),
        ("ml.news2.per_vital.hr", True),
        ("ml.model_version", 1),
        ("ml.shock_index", "0.6"),
        ("ml.shock_index", True),
        ("ml.extra", 1),
        ("ml.shock_index", KeyError),
        ("ml.model_version", KeyError),
    ],
)
def test_check_dashboard_rejects(smoke, path, value):
    assert smoke.check_dashboard(_mutate(path, value)) != ""


def test_check_dashboard_rejects_news2_source_with_prediction_status(smoke):
    msg = dashboard()
    msg["ml"]["source"] = "news2"
    msg["ml"]["prob"] = None
    assert smoke.check_dashboard(msg) != ""


def test_check_dashboard_rejects_prob_when_source_is_news2(smoke):
    msg = dashboard(source="news2", status="unavailable", mode="safe")
    assert smoke.check_dashboard(msg) == ""
    msg["ml"]["prob"] = 0.5
    assert smoke.check_dashboard(msg) != "", "ml.prob must be null when NEWS2 decided"


def test_check_dashboard_rejects_flags_for_absent_vitals(smoke):
    msg = dashboard(flags={"temp": "green"})
    msg["vitals"] = {"hr": 72}
    assert smoke.check_dashboard(msg) != ""


# ---- ack


def ack(msg_id="m-1", astronaut_id="A-01", level=0, source="ml") -> dict:
    return schemas.AckMessage(
        msg_id=msg_id,
        astronaut_id=astronaut_id,
        ts=1731672000000,
        level=level,
        level_name=schemas.LEVEL_NAMES[level],
        source=source,
    ).model_dump()


@pytest.mark.parametrize("level", [0, 1, 2])
@pytest.mark.parametrize("source", ["ml", "news2"])
def test_check_ack_valid(smoke, level, source):
    assert smoke.check_ack(ack(level=level, source=source), "m-1", "A-01") == ""


@pytest.mark.parametrize(
    "reply",
    [
        {**ack(), "type": "error"},
        {**ack(), "ts": 1731672000.5},
        {**ack(), "ts": True},
        {**ack(), "ts": 0},
        {**ack(), "ts": "1731672000000"},
        {**ack(), "level": True},
        {**ack(), "msg_id": "m-2"},
        {**ack(), "astronaut_id": "B-02"},
        {**ack(), "level": 3},
        {**ack(), "level_name": "Vigilancia"},
        {**ack(), "source": "contextual"},
        {**ack(), "extra": 1},
        {k: v for k, v in ack().items() if k != "ts"},
        {
            "type": "error",
            "msg_id": "m-1",
            "error": {"code": "invalid_message", "message": "x", "details": []},
        },
        "ack",
    ],
)
def test_check_ack_rejects(smoke, reply):
    assert smoke.check_ack(reply, "m-1", "A-01") != ""


# ============================================================================= smoke_ws.py: phases with fakes


class FakeWS:
    """Stand-in for websockets.sync.client.connect(...): answers each frame through `respond`."""

    def __init__(self, respond):
        self.respond = respond
        self.sent: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def send(self, data: str) -> None:
        assert isinstance(data, str), "frames must be text JSON"
        self.sent.append(data)

    def recv(self, timeout=None):
        assert timeout is not None, "recv must have a timeout"
        return json.dumps(self.respond(self.sent[-1]))


def ingest_server(source: str = "ml"):
    """A correct /ws/vitals: ack for readings, invalid_json / invalid_message errors otherwise."""

    def respond(frame: str) -> dict:
        try:
            msg = json.loads(frame)
        except ValueError:
            error = {"code": "invalid_json", "message": "x", "details": None}
            return {"type": "error", "msg_id": None, "error": error}
        try:
            parsed = schemas.IngestMessage.model_validate(msg)
        except Exception:
            return {
                "type": "error",
                "msg_id": msg.get("msg_id"),
                "error": {"code": "invalid_message", "message": "x", "details": [{"loc": ["vitals"]}]},
            }
        return {**ack(parsed.msg_id, parsed.astronaut_id, 0, source), "ts": int(parsed.timestamp * 1000)}

    return respond


@pytest.fixture
def ws_log(smoke, monkeypatch):
    """Patch smoke.connect; returns the list of FakeWS objects opened (url in .url)."""
    opened = []

    def install(respond):
        def fake_connect(url, **kwargs):
            assert "open_timeout" in kwargs, "connect must use an open timeout"
            ws = FakeWS(respond)
            ws.url = url
            opened.append(ws)
            return ws

        monkeypatch.setattr(smoke, "connect", fake_connect)
        return opened

    return install


def http_router(routes: dict):
    calls = []

    def fake_http(method, path, body=None):
        calls.append((method, path, body))
        for (m, prefix), answer in routes.items():
            if m == method and path.startswith(prefix):
                return answer(path, body) if callable(answer) else answer
        raise AssertionError(f"unexpected request {method} {path}")

    fake_http.calls = calls
    return fake_http


def test_main_dispatches_every_phase(smoke, monkeypatch):
    called = []
    for name in ("phase_rest_basics", "phase_prediction", "phase_errors", "phase_safe", "phase_counts"):
        monkeypatch.setattr(smoke, name, lambda name=name: called.append((name,)))
    monkeypatch.setattr(smoke, "phase_wait_mode", lambda *a: called.append(("phase_wait_mode", *a)))
    monkeypatch.setattr(smoke, "phase_after_restart", lambda *a: called.append(("phase_after_restart", *a)))

    assert smoke.main([]) == 0
    assert smoke.main(["main"]) == 0
    assert smoke.main(["errors"]) == 0
    assert smoke.main(["wait_mode", "ml", "90"]) == 0
    assert smoke.main(["wait_mode", "safe"]) == 0
    assert smoke.main(["safe"]) == 0
    assert smoke.main(["counts"]) == 0
    assert smoke.main(["after_restart", "3", "330"]) == 0
    assert called == [
        ("phase_rest_basics",),
        ("phase_prediction",),
        ("phase_rest_basics",),
        ("phase_prediction",),
        ("phase_errors",),
        ("phase_wait_mode", "ml", 90.0),
        ("phase_wait_mode", "safe", 60.0),
        ("phase_safe",),
        ("phase_counts",),
        ("phase_after_restart", 3, 330),
    ]


def test_main_unknown_phase_is_a_fail_row(smoke, capsys):
    assert smoke.main(["toString"]) == 1
    (row,) = rows(capsys)
    assert row["status"] == "FAIL" and "unknown phase" in row["detail"]


@pytest.mark.parametrize("argv", [["after_restart", "x", "1"], ["after_restart"], ["wait_mode"]])
def test_main_bad_arguments_are_a_fail_row_not_a_traceback(smoke, capsys, argv):
    assert smoke.main(argv) == 1
    (row,) = rows(capsys)
    assert row["status"] == "FAIL" and argv[0] in row["check"]


def test_main_crash_in_a_phase_is_a_fail_row(smoke, monkeypatch, capsys):
    def boom():
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(smoke, "phase_errors", boom)
    assert smoke.main(["errors"]) == 1
    (row,) = rows(capsys)
    assert row["check"] == "smoke_ws errors completed" and row["status"] == "FAIL"
    assert row["detail"] == "ConnectionRefusedError: refused"


def test_main_exit_code_follows_failed_rows(smoke, monkeypatch, capsys):
    monkeypatch.setattr(smoke, "phase_counts", lambda: smoke.emit("c", False, "x"))
    assert smoke.main(["counts"]) == 1


def test_phase_counts_raises_on_http_error(smoke, monkeypatch):
    monkeypatch.setattr(smoke, "http", lambda method, path, body=None: (503, None))
    with pytest.raises(RuntimeError):
        smoke.counts()


def test_phase_after_restart_pass(smoke, monkeypatch, capsys, ws_log):
    hist = f"/api/v1/crew/{smoke.ML_ID}/history"
    routes = {("GET", hist): (200, [{}] * 330), ("GET", "/api/v1/crew"): (200, [{}] * 4)}
    monkeypatch.setattr(smoke, "http", http_router(routes))
    opened = ws_log(ingest_server("ml"))
    smoke.phase_after_restart(3, 330)
    result = rows(capsys)
    assert [r["status"] for r in result] == ["PASS", "PASS"], result
    assert opened[0].url == smoke.INGEST_WS
    schemas.IngestMessage.model_validate(json.loads(opened[0].sent[0]))


@pytest.mark.parametrize("crew, hist", [(2, 330), (3, 329)])
def test_phase_after_restart_fails_when_counts_drop(smoke, monkeypatch, capsys, ws_log, crew, hist):
    path = f"/api/v1/crew/{smoke.ML_ID}/history"
    routes = {("GET", path): (200, [{}] * hist), ("GET", "/api/v1/crew"): (200, [{}] * crew)}
    monkeypatch.setattr(smoke, "http", http_router(routes))
    ws_log(ingest_server("ml"))
    smoke.phase_after_restart(3, 330)
    assert rows(capsys)[0]["status"] == "FAIL"
    assert smoke.FAILED is True


def test_phase_wait_mode_polls_until_mode(smoke, monkeypatch, capsys):
    answers = iter([OSError("refused"), (503, None), (200, ready("safe", "unavailable", None))])
    answers = [*answers] + [(200, ready("ml", "ok", "gru_v1"))]
    seq = iter(answers)

    def fake_http(method, path, body=None):
        assert (method, path) == ("GET", "/ready")
        item = next(seq)
        if isinstance(item, Exception):
            raise item
        return item

    sleeps = []
    monkeypatch.setattr(smoke, "http", fake_http)
    monkeypatch.setattr(smoke.time, "sleep", sleeps.append)
    smoke.phase_wait_mode("ml", 60)
    (row,) = rows(capsys)
    assert row["status"] == "PASS" and "mode ml" in row["check"]
    assert len(sleeps) == 3


def test_phase_wait_mode_times_out_as_fail(smoke, monkeypatch, capsys):
    safe = ready("safe", "unavailable", None)
    monkeypatch.setattr(smoke, "http", lambda method, path, body=None: (200, safe))
    smoke.phase_wait_mode("ml", 0)
    (row,) = rows(capsys)
    assert row["status"] == "FAIL"


def safe_routes(smoke, latest: dict) -> dict:
    return {
        ("GET", "/ready"): (200, ready("safe", "unavailable", None)),
        ("GET", f"/api/v1/crew/{smoke.SAFE_ID}/latest"): (200, latest),
        ("GET", "/health"): (200, {"status": "ok"}),
    }


def test_phase_safe_pass(smoke, monkeypatch, capsys, ws_log):
    latest = dashboard(level=0, source="news2", status="unavailable", mode="safe", model_version=None)
    monkeypatch.setattr(smoke, "http", http_router(safe_routes(smoke, latest)))
    ws_log(ingest_server("news2"))
    smoke.phase_safe()
    result = rows(capsys)
    assert result and all(r["status"] == "PASS" for r in result), result


def test_phase_safe_fails_when_ml_still_answers(smoke, monkeypatch, capsys, ws_log):
    latest = dashboard()  # mode ml / source ml / prediction
    monkeypatch.setattr(smoke, "http", http_router(safe_routes(smoke, latest)))
    ws_log(ingest_server("ml"))
    smoke.phase_safe()
    statuses = {r["check"]: r["status"] for r in rows(capsys)}
    assert statuses["ML down: reading still acked (source news2)"] == "FAIL"
    assert statuses["ML down: dashboard record mode safe / news2 / unavailable"] == "FAIL"
    assert smoke.FAILED is True


def error_routes(smoke, invalid_id=None) -> dict:
    validation = (422, error_body("validation_error", [{"loc": ["hr"]}]))
    return {
        ("GET", "/api/v1/crew/bad"): invalid_id or (422, error_body("invalid_id")),
        ("PUT", f"/api/v1/crew/{smoke.ERR_ID}/baseline"): validation,
        ("GET", "/api/v1/crew/SMOKE-UNKNOWN/latest"): (404, error_body("not_found")),
    }


def test_phase_errors_pass(smoke, monkeypatch, capsys, ws_log):
    monkeypatch.setattr(smoke, "http", http_router(error_routes(smoke)))
    opened = ws_log(ingest_server("ml"))
    smoke.phase_errors()
    result = rows(capsys)
    assert len(result) == 6 and all(r["status"] == "PASS" for r in result), result
    (ws,) = opened
    assert len(ws.sent) == 3, "invalid reading, invalid JSON and a valid reading on ONE socket"
    assert "rr" in json.loads(ws.sent[0])["vitals"], "the invalid reading uses a non-glossary vital"
    with pytest.raises(ValueError):
        json.loads(ws.sent[1])


def test_phase_errors_detects_non_standard_error_body(smoke, monkeypatch, capsys, ws_log):
    routes = error_routes(smoke, invalid_id=(422, {"detail": [{"msg": "bad"}]}))
    monkeypatch.setattr(smoke, "http", http_router(routes))
    ws_log(ingest_server("ml"))
    smoke.phase_errors()
    first = rows(capsys)[0]
    assert first["check"].startswith("REST invalid id") and first["status"] == "FAIL"


def test_phase_errors_detects_closed_socket_semantics(smoke, monkeypatch, capsys, ws_log):
    """A server that answers the invalid JSON with a msg_id (or no error) fails the invalid_json row."""
    monkeypatch.setattr(smoke, "http", http_router(error_routes(smoke)))
    good = ingest_server("ml")

    def respond(frame):
        reply = good(frame)
        if reply.get("type") == "error" and reply["error"]["code"] == "invalid_json":
            reply["msg_id"] = "guessed"
        return reply

    ws_log(respond)
    smoke.phase_errors()
    statuses = {r["check"]: r["status"] for r in rows(capsys)}
    assert statuses["ws invalid JSON -> error invalid_json"] == "FAIL"
    assert statuses["ws invalid reading -> error invalid_message"] == "PASS"


def test_phase_rest_basics_pass_and_baseline_payload(smoke, monkeypatch, capsys):
    baseline_out = schemas.BaselineOut(
        astronaut_id=smoke.ML_ID, baseline=smoke.BASELINE, updated_at=1, applied_to_ml=True
    ).model_dump()
    crew = [
        {"astronaut_id": "A-01", "name": "Ares", "last_seen": None},
        {"astronaut_id": smoke.ML_ID, "name": "Smoke", "last_seen": 1},
    ]
    router = http_router(
        {
            ("GET", "/health"): (200, {"status": "ok"}),
            ("GET", "/ready"): (200, ready("ml", "ok", "gru_v1")),
            ("PUT", f"/api/v1/crew/{smoke.ML_ID}/baseline"): (200, baseline_out),
            ("GET", "/api/v1/crew"): (200, crew),
        }
    )
    monkeypatch.setattr(smoke, "http", router)
    smoke.phase_rest_basics()
    result = rows(capsys)
    assert len(result) == 4 and all(r["status"] == "PASS" for r in result), result
    put = [c for c in router.calls if c[0] == "PUT"]
    assert put and put[0][2] == smoke.BASELINE


def test_phase_rest_basics_fails_on_unsorted_crew(smoke, monkeypatch, capsys):
    baseline_out = schemas.BaselineOut(
        astronaut_id=smoke.ML_ID, baseline=smoke.BASELINE, updated_at=1, applied_to_ml=True
    ).model_dump()
    crew = [
        {"astronaut_id": "Z-99", "name": "Zed", "last_seen": None},
        {"astronaut_id": smoke.ML_ID, "name": "Smoke", "last_seen": 1},
    ]
    monkeypatch.setattr(
        smoke,
        "http",
        http_router(
            {
                ("GET", "/health"): (200, {"status": "ok"}),
                ("GET", "/ready"): (200, ready("ml", "ok", "gru_v1")),
                ("PUT", f"/api/v1/crew/{smoke.ML_ID}/baseline"): (200, baseline_out),
                ("GET", "/api/v1/crew"): (200, crew),
            }
        ),
    )
    smoke.phase_rest_basics()
    statuses = {r["check"]: r["status"] for r in rows(capsys)}
    assert statuses["REST GET /api/v1/crew 200 (schema)"] == "FAIL"


# ============================================================================= docs


@pytest.fixture(scope="module")
def runbook() -> str:
    return read(RUNBOOK)


@pytest.fixture(scope="module")
def plan() -> str:
    return read(PLAN)


@pytest.mark.parametrize(
    "needle",
    [
        "harness/verify.sh --fast",
        "harness/verify.sh --full",
        "harness/verify.sh --stack",
        "scripts/verify_stack.sh",
        "scripts/smoke_ws.py",
        "KEEP_STACK",
        "8080",
        "8001",
        "8002",
        "docker compose down -v",
        "docker compose up -d",
        "docker compose build",
        "NGINX_LOCAL_RESOLVERS",  # D33 rec 2
    ],
)
def test_runbook_mentions(runbook, needle):
    assert needle in runbook, f"docs/RUNBOOK.md must mention {needle!r}"


def test_runbook_mentions_safe_mode(runbook):
    assert re.search(r"safe mode", runbook, re.I), "RUNBOOK must explain safe mode (NEWS2 only)"
    assert '"mode":"safe"' in runbook or "mode: safe" in runbook


@pytest.mark.parametrize("section", ["build", "run", "test", "stop", "troubleshoot"])
def test_runbook_has_task_section6_sections(runbook, section):
    """TASK §6: how to build, run, test, stop, troubleshoot."""
    headings = [h.lower() for h in re.findall(r"^#{2,3}\s+(.+)$", runbook, re.M)]
    assert any(re.search(rf"\b{section}", h) for h in headings), f"no RUNBOOK heading {section!r}: {headings}"


def test_runbook_warns_that_verify_stack_deletes_the_volume(runbook):
    """D35: verify_stack.sh runs down -v (TASK §7 step 1) and deletes the database volume."""
    section = runbook.split("verify_stack.sh", 1)[1]
    assert re.search(r"delet\w*[^\n]*chiron-data|chiron-data[^\n]*delet", section, re.I), (
        "RUNBOOK must warn that verify_stack.sh deletes the chiron-data volume"
    )


def test_runbook_explains_how_to_read_failures(runbook):
    assert re.search(r"reading a failure|how to read", runbook, re.I), "TASK §7: how to read failures"


STACK_VARS = [
    "HEALTH_TIMEOUT",
    "ML_RECOVER_TIMEOUT",
    "SMOKE_READINGS",
    "KEEP_STACK",
    "SKIP_BUILD",
    "EXEC_TIMEOUT",
]


@pytest.mark.parametrize("var", STACK_VARS)
def test_runbook_env_defaults_match_the_script(runbook, vs_text, var):
    table = dict(re.findall(r"^\|\s*`(\w+)`\s*\|\s*`([^`]*)`\s*\|", runbook, re.M))
    assert var in table, f"RUNBOOK variable table must list {var}"
    assert table[var] == bash_default(vs_text, var), f"RUNBOOK default of {var} differs from verify_stack.sh"


def test_runbook_has_no_secret_values(runbook):
    hits = [line for line in runbook.splitlines() if HARDCODED_SECRET.search(line)]
    assert not hits, "RUNBOOK must not contain secret values:\n" + "\n".join(hits)


def test_runbook_has_no_stale_references(runbook):
    assert not STALE.search(runbook), "RUNBOOK must not mention ml_worker/AutoGluon"


def plan_rows(plan: str) -> dict[str, str]:
    """Work-item table: first cell (item id) -> increment cell."""
    result = {}
    for line in plan.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 3 and re.fullmatch(r"\d+|D32/D33", cells[0]):
            result[cells[0]] = cells[2]
    return result


def test_plan_maps_every_work_item_to_an_increment(plan):
    table = plan_rows(plan)
    items = {str(i) for i in range(1, 12)}
    assert items <= set(table), f"work items missing from the plan: {sorted(items - set(table), key=int)}"
    for item, increment in table.items():
        assert re.fullmatch(r"I[1-5]", increment), f"item {item}: increment {increment!r} is not I1-I5"
    assert {table[i] for i in items} == {"I1", "I2", "I3", "I4", "I5"}, "every increment I1-I5 must be used"
    assert table["11"] == "I5" and table.get("D32/D33") == "I5"


def test_plan_increments_are_in_dependency_order(plan):
    """Item numbers never go back to an earlier increment (I1 <= ... <= I5)."""
    table = plan_rows(plan)
    order = [int(table[str(i)][1]) for i in range(1, 12)]
    assert order == sorted(order), f"increments out of order by item: {order}"


@pytest.mark.parametrize(
    "needle",
    [
        "progress/T001 CREATE BACKEND.md",
        "docs/RUNBOOK.md",
        "scripts/verify_stack.sh",
        "developer",
        "reviewer",
        "tester",
        "qa",
        "ARCHITECTURE.md",
    ],
)
def test_plan_mentions(plan, needle):
    assert needle in plan, f"docs/IMPLEMENTATION_PLAN.md must mention {needle!r} (D32)"


def test_plan_has_dependency_and_deferred_sections(plan):
    headings = " ".join(re.findall(r"^#{2,3}\s+(.+)$", plan, re.M)).lower()
    assert "dependency" in headings, "plan must state the dependency order (D32)"
    assert "deferred" in headings, "plan must list deferred items with reasons (TASK §8)"
    assert re.search(r"contextual", plan, re.I), "the contextual model must be listed as deferred (D4)"


# ============================================================================= D33: cd.yml GIT_SHA


def test_cd_ml_build_passes_git_sha_build_arg():
    cd = yaml.safe_load(read(CD))
    steps = [s for job in (cd.get("jobs") or {}).values() for s in job.get("steps") or []]
    ml_steps = [s for s in steps if re.search(r"-f\s+vitals_ml/Dockerfile\b", str(s.get("run", "")))]
    assert len(ml_steps) == 1, "exactly one cd.yml step must build vitals_ml/Dockerfile"
    step = ml_steps[0]
    build = next(line for line in step["run"].splitlines() if re.search(r"docker\s+build\b", line))
    m = re.search(r"--build-arg[\s=]+GIT_SHA=(\"?)(\$\{\{[^}]*\}\}|\$\{?\w+\}?)\1", build)
    assert m, f"the ML docker build must pass --build-arg GIT_SHA=... (D33): {build.strip()}"
    value = m.group(2)
    if value.startswith("${{"):
        expr = value
    else:
        var = value.strip("${}")
        expr = str((step.get("env") or {}).get(var, ""))
    assert "github.event.workflow_run.head_sha" in expr, (
        "GIT_SHA must be the commit CI tested (workflow_run.head_sha), same as the sha-<commit> tag"
    )
    assert "--build-arg" in build and re.search(r"-f\s+vitals_ml/Dockerfile\s+vitals_ml\b", build)


def test_ml_dockerfile_uses_git_sha_for_the_revision_label():
    text = read(ML_DOCKERFILE)
    assert re.search(r"^ARG\s+GIT_SHA\b", text, re.M), "vitals_ml/Dockerfile must declare ARG GIT_SHA"
    assert re.search(r"org\.opencontainers\.image\.revision=\"?\$\{?GIT_SHA\}?", text), (
        "the revision label must come from GIT_SHA"
    )


# ============================================================================= D33: ?mode= guard


@pytest.fixture(scope="module")
def page_script() -> str:
    m = re.search(r"<script>(.*)</script>", read(INDEX), re.S)
    assert m, "inline <script> not found in frontend/index.html"
    return m.group(1)


GUARD_RE = re.compile(
    r"^[ \t]*if\s*\(\s*!\s*Object\.prototype\.hasOwnProperty\.call\("
    r"\s*\{([^}]*)\}\s*,\s*CONFIG\.mode\s*\)\s*\)"
    r"\s*CONFIG\.mode\s*=\s*['\"]ws['\"]\s*;?[ \t]*$",
    re.M,
)
DISPATCH_RE = re.compile(
    r"^[ \t]*\(\s*\{([^}]*)\}\s*\[\s*CONFIG\.mode\s*\]\s*\|\|\s*(\w+)\s*\)\s*\(\s*\)\s*;?[ \t]*$", re.M
)


def object_keys(literal: str) -> set[str]:
    return {part.split(":")[0].strip().strip("'\"") for part in literal.split(",") if part.strip()}


def test_mode_guard_uses_own_properties_and_precedes_dispatch(page_script):
    guard = GUARD_RE.search(page_script)
    assert guard, "missing `if(!Object.prototype.hasOwnProperty.call({mock:1, ws:1}, CONFIG.mode)) ...='ws'`"
    dispatch = DISPATCH_RE.search(page_script)
    assert dispatch, "connector dispatch `({...}[CONFIG.mode] || openWS)()` not found"
    assert guard.start() < dispatch.start(), "the guard must run before the connector dispatch"
    between = page_script[guard.end() : dispatch.start()]
    assert "CONFIG.mode" not in between, "nothing may change CONFIG.mode between the guard and the dispatch"
    assert object_keys(guard.group(1)) == {"mock", "ws"}, "only the own modes mock/ws are allowed"
    assert object_keys(dispatch.group(1)) == {"mock", "ws"}
    assert dispatch.group(2) == "openWS"


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node not installed; the static guard test above still covers D33")
@pytest.mark.parametrize(
    "mode, expected",
    [
        ("ws", "ws"),
        ("mock", "mock"),
        ("toString", "ws"),
        ("__proto__", "ws"),
        ("constructor", "ws"),
        ("hasOwnProperty", "ws"),
        ("valueOf", "ws"),
        ("__defineGetter__", "ws"),
        ("MOCK", "ws"),
        ("", "ws"),
        ("nope", "ws"),
    ],
)
def test_mode_guard_behaviour_in_node(page_script, mode, expected):
    guard = GUARD_RE.search(page_script).group(0)
    dispatch = DISPATCH_RE.search(page_script).group(0)
    js = "\n".join(
        [
            "const CONFIG = {mode: process.env.CHIRON_MODE};",
            "const called = [];",
            "const mock = () => called.push('mock');",
            "const openWS = () => called.push('ws');",
            guard,
            dispatch,
            "process.stdout.write(JSON.stringify(called));",
        ]
    )
    result = subprocess.run(
        [NODE, "-e", js],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "CHIRON_MODE": mode},
    )
    assert result.returncode == 0, f"?mode={mode!r} crashed the page: {result.stderr}"
    assert json.loads(result.stdout) == [expected], f"?mode={mode!r} must start exactly one {expected}"


# ============================================================================= lint scope includes scripts


def test_verify_sh_ruff_scope_includes_scripts():
    text = read(VERIFY)
    runs = [line for line in text.splitlines() if re.search(r"-m\s+ruff\s+check\b", line)]
    assert runs, "verify.sh must run ruff check"
    for line in runs:
        scope = set(re.findall(r"\b(app|tests|scripts)\b", line))
        assert scope == {"app", "tests", "scripts"}, (
            f"verify.sh ruff must cover app tests scripts: {line.strip()}"
        )


def test_ci_backend_ruff_scope_includes_scripts():
    ci = yaml.safe_load(read(CI))
    runs = [str(s.get("run", "")) for s in ci["jobs"]["backend"].get("steps") or []]
    lint = [r for r in runs if re.search(r"\bruff\s+check\b", r)]
    assert lint, "ci.yml backend job must run ruff check"
    assert any(re.search(r"\bruff\s+check\b[^\n]*\bscripts\b", r) for r in lint), (
        "ci.yml backend ruff must include scripts"
    )


def test_ruff_config_does_not_exclude_scripts():
    text = read(RUFF_TOML)
    m = re.search(r"exclude\s*=\s*\[([^\]]*)\]", text)
    excluded = re.findall(r"\"([^\"]+)\"", m.group(1)) if m else []
    bad = [e for e in excluded if e.rstrip("/").startswith("scripts")]
    assert not bad, f"ruff.toml must not exclude scripts/: {bad}"
