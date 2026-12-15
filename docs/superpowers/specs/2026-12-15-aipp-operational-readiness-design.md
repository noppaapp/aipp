# AIPP Operational Readiness — Design

Date: 2026-12-15
Repository: noppaapp/aipp
Base: main at 03669365437f1f7d1f63ac0fe8ba504dba215b90

## Intent
Make repository-level verification and live operational readiness distinguishable and repeatable. Preserve the frozen AIPP v1.1.1 contract. The system must never report live readiness merely because unit tests or a GitHub Actions run succeeded.

## Goals
- Use the same supported Python minor version in CI, the AIPP pipeline, and Render.
- Reduce the CI workflow's GitHub permission to the minimum required for tests.
- Expose safe boolean runtime readiness signals for the AIPP Drive root and Authority Gate configuration.
- Keep the public health endpoint free of OAuth-client fingerprints and diagnostic identifiers.
- Correct readiness documentation to distinguish code/CI proof from live Drive, authenticated panel, signed approval, and controlled execution proof.
- Preserve evidence and explicit blockers; do not manufacture a successful live-operation claim.

## Non-goals
- Do not modify AIPP.md or the frozen v1.1.1 protocol.
- Do not overwrite or repair canonical Google Drive PROJECT_BOOT.md or AUTHORITY_LOG.md.
- Do not create, sign, or approve an Authority Gate decision on behalf of the operator.
- Do not execute a production Noppa task, modify Drive content, change Render secrets, deploy, merge, or alter branch-protection settings as part of this branch.
- Do not add agents, Graph Solver, a database, or a new orchestration layer.

## Approaches
1. Broad runtime redesign: replace the current panel/runtime and introduce new orchestration. Rejected because the existing architecture and tests already cover deterministic lifecycle behavior; this expands risk without closing the known proof gap.
2. Minimal operational hardening (selected): align runtime versions and permissions, expose only non-secret readiness booleans, remove public diagnostic fingerprint leakage, and make readiness criteria truthful. This addresses observed drift with the smallest surface area.
3. Documentation-only freeze: retain code unchanged and only record known blockers. Rejected because environment mismatch and missing safe readiness signals are actionable, low-risk gaps.

## Constraints
- Human approval remains external and cryptographically verifiable.
- No aipp_state.json or Git-persisted runtime state.
- Canonical Drive state remains the source of truth.
- Secrets are never returned by diagnostics or written to repository files.
- A successful CI run is necessary but not sufficient for production readiness.
- All production-code changes require regression tests.

## Acceptance
- CI and AIPP pipeline use Python 3.13, matching .python-version and Render's configured Python 3.13.5.
- CI uses contents: read; the AIPP pipeline retains only the write permission needed by its temporary GitHub proof-branch step.
- Authenticated /api/diagnostics reports whether AIPP Drive root and Authority Gate public key are configured, without returning values.
- Public /health does not expose the OAuth client fingerprint.
- Tests prove the new diagnostic contract and public-health privacy behavior.
- The real GitHub integration test runs in a separate write-enabled CI job; the default full-suite job remains contents: read.
- Readiness docs explicitly retain PARTIAL until the canonical Drive bootstrap is valid, the authenticated panel is checked, and a separately authorized real task completes with artifact verification.
- No live production mutation is performed by this change.

## Known external blockers
The existing AIPP_EXECUTION_PROOF.md records that the live Drive PROJECT_BOOT.md did not satisfy the canonical parser and that no production task was approved or executed. The connected Render audit confirms that required secret names are configured, including AIPP_AUTHORITY_PUBKEY, provider keys, both Drive roots, and runtime/panel tokens; values were not read. The live canonical Drive state and a signed human approval must still be checked through the operator-authorized flow.