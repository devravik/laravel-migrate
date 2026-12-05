---
name: verify
description: >-
  Verify build health, native tests, behavioural equivalence, database delta
  parity, security boundaries, and deployment readiness for a migrated Laravel Go
  or Laravel Rust application. Use when the user runs /laravel-migrate:verify.
---

# Laravel Migrate: Verify

Validate that the migrated target application compiles cleanly, passes native checks and tests, preserves source behavioural and database contracts, and is ready for safe deployment.

## Prerequisites & Guardrails

- Confirm `.laravel-migrate/state.json` identifies the PHP source and Go/Rust target.
- **Database safety**: Execute verification only against isolated test databases or cloned baselines—never against production.
- **Honest status reporting**: Classify every feature and gate strictly as `verified`, `partially_verified`, `unverified`, `blocked`, or `failed`. Never skip a failed check silently.

## Verification Gates

1. **Runtime & Dependency Independence**
   - Verify the target compiles and runs without depending on `php` or `composer` at runtime (unless explicitly exempted in the plan).
   - Confirm lockfiles (`go.sum` / `Cargo.lock`) match `.laravel-migrate/framework-intelligence/<target>/version.json`.

2. **Native Build, Format, Lint & Tests**
   Run the target's exact commands from `targets/<go|rust>/verification.md` and `<target_path>/AGENTS.md`:
   - Go: `gofmt -l .`, `go vet ./...`, `go test ./...`
   - Rust: `cargo fmt --check`, `cargo clippy --all-targets`, `cargo test`
   - Frontend (if present): `npm run types:check`, `npm run check`, `npm run build`

3. **Behavioural & Workflow Parity** (`references/behavioural-equivalence.md`)
   - Compare HTTP status codes, JSON/HTML payload shapes, validation error structures, auth/403/401 boundaries, redirects, headers, and side effects (queued jobs, emails, events) against captured contracts in `.laravel-migrate/contracts/`.

4. **Database Continuity & Delta Parity** (`references/database-equivalence.md`)
   - Verify target schema compatibility with the source schema (tables, columns, types, nullability, defaults, keys, constraints, indexes).
   - Compare post-action database state transitions on isolated test databases.

5. **Security & Deployment Readiness** (`references/security-rules.md`, `references/deployment-requirements.md`)
   - Verify auth, authorization policies, tenant scoping, CSRF/session handling, mass-assignment/validation, and secret hygiene.
   - Verify `deployment/` artifacts (Dockerfile/systemd, workers, scheduler, health checks, rollback runbook, cutover checklist).

6. **Persist Parity Report**
   Write `.laravel-migrate/reports/parity-report.md` and update `.laravel-migrate/state.json`. Require explicit user approval before any production cutover or deployment.
