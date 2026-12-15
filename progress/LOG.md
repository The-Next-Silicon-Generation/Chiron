
### T001 — close — orchestrator — 2026-11-16
T001 CREATE BACKEND implemented in 5 increments (developer → reviewer → tester → qa per increment). Final QA READY: 1432 tests, verify.sh --full PASS, scripts/verify_stack.sh 51/0/0. Open human actions: .env.example (blocked by T000 decision 18), git rm 2 placeholder tests, commit/merge, doc-owner drift. Full log: progress/T001 CREATE BACKEND.md.

### SDD mode change — human decision — 2026-12-14
The project moves from **spec-as-source** to **spec-anchored** SDD: specs are kept and maintained after
implementation, every change starts at the spec, and a behaviour change must update its spec in the same PR
(drift = defect, fixed in whichever side is wrong). README.md rewritten (MVP features, future features,
documentation map, workflow). Pending for the doc owner: CLAUDE.md still says "if a spec conflicts with code,
the spec wins" (spec-as-source wording) and must be updated to the spec-anchored rule.
