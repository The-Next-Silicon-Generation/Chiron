# TASK-001 — Backend Implementation

| Field        | Value                                                        |
|--------------|--------------------------------------------------------------|
| Task ID      | TASK-001                                                     |
| Owner        | Orchestrator agent                                           |
| Executors    | Sub-agents defined in `CLAUDE.md`                            |
| Sources of truth | `CLAUDE.md` (agents & workflow), `architectures.md` (backend design), infra agreement (current version) |
| Status       | Implemented & verified — awaiting human: .env.example (D30), commit, git rm placeholders, merge |

---

## 1. Objective

Turn the backend architecture agreed in `architectures.md` — which today exists **only as a design** — into working, tested code. Connect it to the existing **frontend** and the **predictive ML model**, package everything in **Docker** according to the current infra agreement, and **prove it runs** by bringing the stack up and verifying it end to end.

The orchestrator does not write the bulk of the code itself. It plans, delegates to the agents defined in `CLAUDE.md`, reviews their output, and drives an **agent loop** until every acceptance criterion in §8 passes.

---

## 2. Scope

### In scope
1. **Backend implementation** — every component, endpoint, service, data model and integration described in `architectures.md`.
2. **Frontend integration** — the backend exposes the API the frontend needs; frontend calls are wired to the real backend (no mocks left in the integration path).
3. **Predictive ML model integration** — the backend loads/calls the existing predictive model through a clean, isolated interface (adapter/service layer), with input validation and error handling.
4. **Containerization** — Dockerfile(s) and `docker-compose` (or the equivalent defined in the infra agreement) for backend + frontend + ML model + any required dependency (DB, cache, queue) **as already agreed**.
5. **Local deployment verification** — build and start the stack in Docker and run the verification suite in §7.

### Out of scope (do NOT do)
- Building or training the **contextual ML** model.
- **Infrastructure as Code** (Terraform, Pulumi, CloudFormation, Ansible, Helm, etc.).
- Retraining or modifying the predictive model's internals.
- Cloud deployment, CI/CD pipelines (unless already part of the infra agreement), production hardening beyond what `architectures.md` requires.

If a step appears to require out-of-scope work, **stop that step, stub the boundary behind an interface, and log it** in `docs/DECISIONS.md` as a follow-up task.

---

## 3. Ground rules for the orchestrator

1. **Read before acting.** Before any delegation, read `CLAUDE.md`, `architectures.md` and the infra agreement in full. Produce a short summary of: agents available and their roles, components to build, external contracts (frontend, ML), and infra constraints.
2. **The documents win.** Never invent architecture. If `architectures.md` defines something, implement it as defined. If it is silent or ambiguous:
   - choose the simplest option consistent with the rest of the architecture,
   - record it in `docs/DECISIONS.md` (context → decision → alternatives → consequence),
   - flag it in the final report.
   If it is **contradictory** or the decision is hard to reverse (data model, auth model, public API shape), **pause and ask the human** before building on it.
3. **Respect agent roles.** Delegate each work item to the agent whose role in `CLAUDE.md` matches it. Do not let one agent silently do another agent's job. Give every delegation: the goal, the relevant excerpt of the architecture, inputs, expected outputs, and its acceptance checks.
4. **Contracts first.** Define and freeze the API contract (OpenAPI spec or equivalent) and the ML adapter interface **before** parallel implementation starts. Frontend and backend work against the same contract.
5. **Small, verifiable increments.** Every increment must build and pass its tests before the next one starts. No "big bang" integration at the end.
6. **No secrets in code or images.** Use environment variables and a committed `.env.example`; `.env` stays git-ignored.

---

## 4. Agent loop

Run the following loop per work item (component, endpoint group, integration, container):

```
PLAN      → Orchestrator breaks the item into tasks, assigns agents, states acceptance checks
IMPLEMENT → Assigned agent writes code + tests
VERIFY    → Build, lint, type-check, run tests (unit → integration)
REVIEW    → Orchestrator (or reviewer/security agent, if defined in CLAUDE.md) checks
            against architectures.md, the contract, and security basics
DECIDE    → All checks green → mark done, move on
            Failure           → feed the exact error/review notes back to the agent and loop
```

**Loop guardrails**
- Max **5 iterations** per work item. If still failing, stop, write a diagnosis (what was tried, the failing output, suspected root cause) and escalate to the human.
- Never "fix" a failing test by deleting it, skipping it, or weakening its assertions without logging why in `DECISIONS.md`.
- Keep a running progress log in `docs/PROGRESS.md` (item, agent, iteration count, status).

---

## 5. Execution phases

### Phase 0 — Discovery & plan
- Summarize the three source documents (see §3.1).
- Inventory existing code: frontend (what API calls it makes / expects), predictive model (format, how it is loaded, inputs/outputs, runtime requirements).
- Produce `docs/IMPLEMENTATION_PLAN.md`: work items, agent assignments, dependency order, which items can run in parallel.

**Exit:** plan exists and maps every component in `architectures.md` to a work item.

### Phase 1 — Contracts & skeleton
- API contract (`docs/api/openapi.yaml` or the format defined in the architecture), covering every endpoint the frontend needs.
- ML adapter interface: request/response schemas, timeout, error model, versioning of the model artifact.
- Backend project skeleton following the architecture's layering: config, logging, error handling, health endpoint (`/health` liveness, `/ready` readiness incl. DB + ML availability).

**Exit:** skeleton builds, health endpoints respond, contract reviewed.

### Phase 2 — Core backend
- Data models, persistence layer and migrations (if a DB is in the architecture).
- Business services and endpoints, in the dependency order of the plan.
- Validation, authentication/authorization (as specified), consistent error responses, structured logging.
- Unit tests for services; integration tests for endpoints.

**Exit:** all endpoints in the contract implemented and tested; contract tests pass.

### Phase 3 — ML predictive model integration
- Implement the adapter: load the model (or call its service) exactly as the architecture defines.
- Input validation and schema checks before inference; graceful failure (timeouts, model unavailable → clear error, no crash).
- Tests: adapter unit tests with a fixture input and a known expected output shape; one integration test with the real model.

**Exit:** prediction endpoint(s) return valid results through the backend.

### Phase 4 — Frontend integration
- Point the frontend to the backend via configuration (env var / runtime config, no hard-coded URLs).
- Remove mocks from the integration path; handle CORS as the architecture requires.
- Verify each frontend feature that depends on the backend works against the real API.

**Exit:** frontend ↔ backend ↔ ML flow works locally.

### Phase 5 — Containerization
Follow the infra agreement as it stands today. Unless it says otherwise:
- One Dockerfile per service, **multi-stage**, minimal base image, pinned versions, **non-root user**, `.dockerignore`.
- `docker-compose.yml` with all services, internal network, named volumes for persistence, `depends_on` with `condition: service_healthy`, and `HEALTHCHECK` on every service.
- Config only through env vars; `.env.example` documents every variable.
- ML model artifact mounted or baked in exactly as the infra agreement states.

**Exit:** `docker compose build` succeeds with no errors.

### Phase 6 — Deployment verification
See §7. **Exit:** every check passes on a clean build.

---

## 6. Deliverables

```
/backend/                     # source code per architectures.md
/backend/tests/               # unit + integration tests
/docker/ or service Dockerfiles
docker-compose.yml
.env.example
scripts/verify_stack.sh       # automated verification (see §7)
docs/IMPLEMENTATION_PLAN.md
docs/PROGRESS.md
docs/DECISIONS.md
docs/api/openapi.yaml         # or the contract format chosen
docs/RUNBOOK.md               # how to build, run, test, stop, troubleshoot
```

---

## 7. Docker verification (stack bring-up test)

Create `scripts/verify_stack.sh` that runs the following automatically and exits non-zero on any failure:

1. `docker compose down -v` (clean state)
2. `docker compose build --no-cache`
3. `docker compose up -d`
4. Wait for all services to report **healthy** (with a timeout, e.g. 120 s); on timeout, dump `docker compose ps` and the logs of unhealthy services.
5. **Smoke tests:**
   - `GET /health` and `GET /ready` → 200
   - One representative request per endpoint group → expected status and response schema
   - One prediction request through the backend → valid model output
   - Frontend reachable and able to call the backend (at minimum: frontend URL returns 200 and the configured API base URL is reachable from the frontend container)
6. **Error-path checks:** invalid input → 4xx with the standard error body; ML unavailable → handled error, backend stays up.
7. **Restart check:** `docker compose restart backend` → becomes healthy again; persisted data survives (if a DB exists).
8. Scan container logs for unhandled exceptions / stack traces.
9. Print a pass/fail summary table.

Document how to run it (and how to read failures) in `docs/RUNBOOK.md`.

---

## 8. Acceptance criteria (Definition of Done)

- [ ] Every component in `architectures.md` is implemented or explicitly deferred with a logged reason.
- [ ] API contract exists and the implementation passes contract tests.
- [ ] Unit + integration tests pass; no skipped tests without justification.
- [ ] Frontend uses the real backend for all integrated features.
- [ ] Predictive model is served through the backend with validation and graceful failure.
- [ ] `docker compose build` and `up` succeed from a clean clone with only `.env` filled from `.env.example`.
- [ ] All services report healthy; `scripts/verify_stack.sh` passes end to end.
- [ ] No secrets committed; containers run as non-root.
- [ ] Nothing out of scope (contextual ML, IaC) was built.
- [ ] `DECISIONS.md`, `PROGRESS.md` and `RUNBOOK.md` are up to date.

---

## 9. Final report (orchestrator → human)

When done (or blocked), deliver a concise report with:
1. What was built, mapped to the architecture's components.
2. Verification results (output summary of `verify_stack.sh`).
3. Decisions taken where the architecture was silent or ambiguous.
4. Open issues, risks, and proposed follow-up tasks (e.g., TASK-002 contextual ML, TASK-003 IaC).
5. Exact commands to reproduce the run locally.