# AIPP Operational Readiness Implementation Plan

> Execute task-by-task. Every production behavior change requires a failing test first.

**Goal:** Close known operational-readiness gaps without changing the frozen AIPP v1.1.1 protocol.

**Architecture:** Preserve the current Flask panel, standalone runtime, Google Drive canonical state, deterministic runner, and Authority Gate. Make narrowly scoped runtime diagnostics and deployment configuration changes, then correct release-readiness evidence.

**Tech Stack:** Python 3.13, Flask, pytest, GitHub Actions, Render.

**Spec:** docs/superpowers/specs/2026-12-15-aipp-operational-readiness-design.md

## Global Constraints
- Do not modify AIPP.md or canonical Drive state.
- Do not weaken the Authority Gate or bypass signed human approval.
- Do not expose secret values, OAuth identifiers, or credential fingerprints publicly.
- Keep runtime state ephemeral; do not add aipp_state.json.
- A successful CI run is necessary but not sufficient for production readiness.
- Do not merge or deploy from this feature branch.

## Review Focus
- Missing AIPP Drive root must be reported as not configured, not inferred from the Noppa Drive root.
- Missing Authority Gate public key must be reported as not configured without exposing its value.
- Public health must remain a simple liveness signal and disclose no OAuth fingerprint.
- Python 3.13 compatibility must be proven by the full CI suite.
- Documentation must not claim live readiness while canonical Drive bootstrap and signed production execution remain unverified.

---

### Task 1: Runtime diagnostics and public health privacy

Files: tests/test_provider_diagnostics.py, runtime_service.py, tests/test_panel.py, panel/index.html

Interfaces:
- GET /api/diagnostics remains authenticated and read-only.
- Add boolean fields aipp_drive_configured and authority_gate_configured.
- Preserve existing noppa_drive_configured and provider-presence fields.
- GET /health remains public and returns liveness only; remove oauth_client_fingerprint.

- [x] Add tests asserting both readiness booleans reflect environment presence and no secret value is serialized.
- [x] Add a test asserting public /health omits oauth_client_fingerprint.
- [x] Run targeted tests and confirm expected failures.
- [x] Implement minimal runtime changes.
- [x] Run targeted tests and then the full pytest suite.

### Task 2: Reproducible Python runtime and least-privilege CI

Files: .github/workflows/ci.yml, .github/workflows/aipp-pipeline.yml

Interfaces:
- Use Python 3.13 in both workflows, matching .python-version and Render PYTHON_VERSION=3.13.5.
- Set CI workflow permissions to contents: read.
- Keep the pipeline contents: write permission only because its existing proof step creates and deletes a temporary branch.

- [x] Update the two workflow Python versions.
- [x] Reduce the default CI job permission to contents: read.
- [x] Gate the real external GitHub integration test behind AIPP_RUN_EXTERNAL_GITHUB_TESTS.
- [x] Run that single integration test in a separate contents: write job; keep the normal full-suite job read-only.
- [x] Push the branch and inspect both fresh GitHub Actions jobs.
- [x] Confirmed on final feature-branch head: 161 passed, 1 skipped in the read-only job; 1 real GitHub integration test passed in the write-enabled job. The updated AIPP Pipeline is configured for Python 3.13 but has not yet run against main.

### Task 3: Truthful readiness evidence

Files: AIPP_FINAL_READINESS.md, AIPP_EXECUTION_PROOF.md

Interfaces:
- Distinguish repository/CI readiness from live operational readiness.
- Retain PARTIAL for live execution until every external gate is independently evidenced.
- Do not rewrite historical test counts, commit IDs, or prior scan results as current facts.

- [x] Update readiness gate to include canonical Drive bootstrap validation, authenticated panel validation, signed human approval, controlled execution, and artifact verification.
- [x] Record current known blockers and checks not run in this branch.
- [x] Review the diff for claims that exceed available evidence.

### Task 4: Final verification and handoff

Files: no additional production files unless a failing verification requires a scoped fix.

- [x] Inspect the complete branch diff.
- [x] Verified exact branch head b0695eec4146d9fe57bf66b352547fe7976584a3: both CI jobs succeeded.
- [x] Confirm no canonical protocol, secrets, or Drive content changed.
- [x] Remaining live gates are recorded in AIPP_FINAL_READINESS.md. No merge or deploy was performed.

## Execution boundary
This branch may be pushed and tested. Production deployment, main-branch merge, Render configuration changes, Google Drive canonical-file changes, and any signed approval or production task remain outside this plan.