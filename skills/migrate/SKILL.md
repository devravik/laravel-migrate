---
name: migrate
description: >-
  Execute an incremental, framework-native Laravel PHP to Laravel Go or Laravel
  Rust migration following the approved plan and target framework skills.
  Builds complete vertical features with native tests and quality gates. Use
  when the user runs /laravel-migrate:migrate --target=go|rust.
---

# Laravel Migrate: Migrate

Implement planned features incrementally into the target Laravel Go or Laravel Rust application using the target's own instructions, skills, and idioms.

## Prerequisites & Guardrails

- Confirm `.laravel-migrate/state.json`, `.laravel-migrate/plans/<target>/migration-plan.md`, and `.laravel-migrate/framework-intelligence/<target>/version.json` exist.
- **Never modify PHP source files.**
- **Never overwrite existing target implementations** without reading and merging carefully.
- **Never write to a production database.**

## Execution Loop (Per Feature Slice)

1. **Select next dependency-ready feature** from `.laravel-migrate/plans/<target>/`.
2. **Load native target guidance**:
   - Read `<target_path>/AGENTS.md`.
   - Read the full `SKILL.md` for every mapped skill in `<target_path>/.agents/skills/` (e.g., `writing-laravel-go-apps` or `writing-laravel-rust-apps`, `database-and-models`, `validation-and-input`, `auth-and-authorization`, `queues-and-workflows`, `testing-laravel-*-apps`, `inertia-frontend`).
   - Re-read version-matched framework docs inside `<target_path>` whenever an API is uncertain.
3. **Implement a complete vertical slice** (not isolated syntax translations):
   - Routes, resource handlers, request validation, authorization policies, domain services/operations, models, migrations/schema bindings, jobs/events, and frontend pages (if Inertia/React/etc.).
   - Follow `targets/<go|rust>/architecture-rules.md` and `references/pragmatic-solid.md`.
4. **Write native feature tests** using the target framework's testing utilities (`tests.New(t)` in Go, `#[laravel::test]` in Rust, subsystem fakes for queues/mail/events).
5. **Run native quality gates** (confirmed against `<target_path>/AGENTS.md`):
   - **Go**: `gofmt -w .`, `go vet ./...`, `go test ./...`, plus `npm run types:check && npm run check && npm run build` if frontend exists.
   - **Rust**: `cargo fmt`, `cargo clippy --all-targets`, `cargo test`, plus `npm run types:check && npm run check && npm run build` if frontend exists.
6. **Review & checkpoint**:
   - Perform Pragmatic SOLID and security review (`architecture-reviewer`).
   - Record feature status (`implemented`, `tests_passing`, pending parity verification) in `.laravel-migrate/progress/` and `.laravel-migrate/state.json`.
   - Do **not** mark a feature `verified` until `/laravel-migrate:verify` confirms behavioural and database parity.
