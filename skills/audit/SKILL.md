---
name: audit
description: >-
  Audit an existing Laravel PHP workspace, detect sibling Laravel Go or Laravel
  Rust targets, analyze source architecture, database schema, packages, routes,
  tests, and initialize persistent state in .laravel-migrate/. Use when the
  user runs /laravel-migrate:audit or asks to audit a Laravel project for
  migration to Go or Rust.
---

# Laravel Migrate: Audit

Inspect the workspace, detect the Laravel PHP source application and any sibling Laravel Go/Rust targets, analyze the source codebase deterministically, synthesize baseline behavioural contracts, and persist state under `.laravel-migrate/`.

## Safety Rules

- **Read-only on source PHP**: Do not modify any file inside the Laravel PHP source directory.
- **No production DB writes**: Never execute write queries or migrations against a production database.
- **No guessing on ambiguity**: If multiple PHP apps or multiple candidate targets exist, present the candidates and ask the user to choose before persisting `state.json`.

## Resolving `<plugin-root>` (Plugin & `skills.sh` Standalone)

If `<plugin-root>/engine` is not adjacent to this skill (for example when installed via `npx skills add devravik/laravel-migrate`), resolve `LARAVEL_MIGRATE_ROOT` from `$LARAVEL_MIGRATE_ROOT`, `~/.local/share/laravel-migrate`, or `~/.gemini/config/plugins/laravel-migrate` (cloning `https://github.com/devravik/laravel-migrate.git` to `~/.local/share/laravel-migrate` with user confirmation if absent).

## Execution Steps

1. **Locate workspace & detect projects**
   ```bash
   python3 <plugin-root>/engine/project-discovery/discover.py --workspace .
   ```
   Confirm PHP source root, verified sibling Go/Rust targets (discovery scans workspace root and immediate child directories), and available local toolchains.

2. **Initialize persistent migration workspace & source fingerprint**
   ```bash
   python3 <plugin-root>/engine/checkpoint-manager/state_manager.py init --workspace . --source <source_path> [--go-target <go_path>] [--rust-target <rust_path>] [--active-target <go|rust>]
   ```
   Register additional/later sibling targets with `state_manager.py set-target --workspace . --kind <go|rust> --path <target_path>`. On subsequent sessions, verify whether the PHP source changed:
   ```bash
   python3 <plugin-root>/engine/checkpoint-manager/state_manager.py check-drift --workspace .
   ```

3. **Run deterministic Laravel source & capability-based dependency analysis**
   ```bash
   python3 <plugin-root>/engine/source-analysis/audit_laravel.py --source <source_path> --output .laravel-migrate/audit --run-artisan
   ```
   (Add `--discover --check-versions` when online to also run live capability discovery; omit `--run-artisan` only if `php` / `vendor/` is absent. Full package re-discovery runs again at `/laravel-migrate:plan` time.) Produces `inventory.json`, `packages.json`, `package-recommendations.json` (actual PHP source usage signals, extracted capabilities, ecosystem search queries, and verification status), `database.json` (secrets redacted), and `audit-report.md`.

4. **Synthesize baseline contracts (and optional live capture against local isolated server)**
   ```bash
   python3 <plugin-root>/engine/behaviour-capture/capture.py from-audit --audit-dir .laravel-migrate/audit --source <source_path> --output .laravel-migrate/contracts
   ```
   Optionally capture live HTTP contracts from a local isolated test server using `scripts/capture-http.sh http --base-url <url> --scenarios <scenarios.json> --output .laravel-migrate/contracts`.

5. **If an existing Go/Rust target was detected, run Framework Intelligence & Target Reconciliation**
   ```bash
   python3 <plugin-root>/engine/framework-intelligence/discover.py --target <target_path> --kind <go|rust> --output .laravel-migrate/framework-intelligence/<go|rust>
   python3 <plugin-root>/engine/target-adapters/adapter.py inspect --target <target_path> --kind <go|rust>
   ```

6. **Report results & next step**
   Summarize detected source, target status, key risks/packages, and recommend `/laravel-migrate:plan --target=go` or `/laravel-migrate:plan --target=rust`.
