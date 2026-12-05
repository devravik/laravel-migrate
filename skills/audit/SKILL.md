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

Inspect the workspace, detect the Laravel PHP source application and any sibling Laravel Go/Rust targets, analyze the source codebase deterministically, and persist state under `.laravel-migrate/`.

## Safety Rules

- **Read-only on source PHP**: Do not modify any file inside the Laravel PHP source directory.
- **No production DB writes**: Never execute write queries or migrations against a production database.
- **No guessing on ambiguity**: If multiple PHP apps or multiple candidate targets exist, present the candidates and ask the user to choose before persisting `state.json`.

## Execution Steps

1. **Locate workspace & detect projects**
   Run the deterministic workspace detector from the workspace root (or target workspace path):
   ```bash
   python3 <plugin-root>/engine/project-discovery/discover.py --workspace .
   ```
   Confirm:
   - Detected Laravel PHP source root (`composer.json` with `laravel/framework`, `artisan`, PHP/Laravel version).
   - Detected sibling targets (only counted if verified as official Laravel Go or Laravel Rust projects via manifest + bootstrap + `AGENTS.md` / `.agents/skills/`).
   - Available local toolchains (`php`, `composer`, `go`, `cargo`, `laravel`, `node`, `npm`, `python3`).

2. **Initialize persistent migration workspace**
   ```bash
   python3 <plugin-root>/engine/checkpoint-manager/state_manager.py init --workspace . --source <source_path>
   ```
   This initializes `.laravel-migrate/state.json`, `.laravel-migrate/source-fingerprint.json`, and subdirectories (`audit/`, `contracts/`, `plans/`, `progress/`, `verification/`, `deployment/`, `reports/`, `framework-intelligence/`).

3. **Run deterministic Laravel source analysis**
   ```bash
   python3 <plugin-root>/engine/source-analysis/audit_laravel.py --source <source_path> --output .laravel-migrate/audit
   ```
   Review generated artifacts:
   - `.laravel-migrate/audit/inventory.json` (routes, controllers, models, migrations, jobs, events, listeners, policies, middleware, form requests, commands, tests)
   - `.laravel-migrate/audit/packages.json` (Composer & NPM dependencies)
   - `.laravel-migrate/audit/database.json` (connection driver, migration count, tables/columns summary — secrets redacted)
   - `.laravel-migrate/audit/audit-report.md`

4. **If an existing Go/Rust target was detected, run Framework Intelligence discovery**
   ```bash
   python3 <plugin-root>/engine/framework-intelligence/discover.py --target <target_path> --kind <go|rust> --output .laravel-migrate/framework-intelligence/<go|rust>
   ```

5. **Deepen with specialist analysis (optional for complex apps)**
   Delegate focused reviews to `laravel-source-analyst`, `database-analyst`, `behaviour-analyst`, and `package-compatibility-analyst` (or perform sequentially if running in a single-agent runtime).

6. **Report results & next step**
   Summarize the detected source, target status (existing vs. will initialize on plan/migrate), toolchain readiness, key risks/unsupported packages, and recommend running `/laravel-migrate:plan --target=go` or `/laravel-migrate:plan --target=rust`.
