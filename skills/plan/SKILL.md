---
name: plan
description: >-
  Plan a framework-native migration from the audited Laravel PHP application to
  Laravel Go or Laravel Rust. Initializes or inspects the sibling target,
  discovers its AGENTS.md, built-in skills, version, and docs, and produces a
  feature-by-feature migration plan. Use when the user runs
  /laravel-migrate:plan --target=go|rust or asks to plan the Go/Rust migration.
---

# Laravel Migrate: Plan

Create an evidence-backed, framework-native migration plan for `--target=go` or `--target=rust`.

## Prerequisites

- Confirm `.laravel-migrate/state.json` and `.laravel-migrate/audit/inventory.json` exist. If missing, run the `audit` workflow first.
- Confirm the requested target (`go` or `rust`). Ask the user if omitted.

## Execution Steps

1. **Detect or prepare the target application**
   - Check `.laravel-migrate/state.json` and sibling directories (`<app>-go` or `<app>-rust`).
   - **Case A (Existing target detected)**: Verify official Laravel Go/Rust identity via `engine/project-discovery/discover.py`. Inspect existing handlers, models, routes, migrations, and config so nothing is blindly overwritten.
   - **Case B (No target exists)**: Propose the sibling destination path (`../<app>-go` or `../<app>-rust`). If the user approves initialization now (or using `laravel new <name> --go` / `--rust`), initialize it via the official `laravel` CLI and record the exact path in `.laravel-migrate/state.json`.

2. **Bootstrap Framework Intelligence (Mandatory)**
   Never guess target framework APIs from PHP Laravel or memory. Run:
   ```bash
   python3 <plugin-root>/engine/framework-intelligence/discover.py --target <target_path> --kind <go|rust> --output .laravel-migrate/framework-intelligence/<go|rust>
   ```
   Read the generated snapshot AND the target project's live files:
   - `<target_path>/AGENTS.md`
   - `<target_path>/.agents/skills/*/SKILL.md`
   - `skills/plan/references/go-capabilities.md` or `rust-capabilities.md`
   - `targets/<go|rust>/discovery.md` and `architecture-rules.md`

3. **Two-stage planning per feature**
   - **Stage A (Source Understanding)**: Map source controllers/routes, models, validation, policies, database transactions, jobs, events, and frontend pages from `.laravel-migrate/audit/inventory.json`.
   - **Stage B (Target-Native Design)**: Design idiomatic Go or Rust implementations following Pragmatic SOLID (`references/pragmatic-solid.md`) and the target's native skills. Record which target `.agents/skills/` apply to each feature.

4. **Database continuity & package compatibility**
   - Enforce database continuity (`references/database-equivalence.md`): preserve existing schema, keys, constraints, precision, and records.
   - Flag PHP packages without direct framework equivalents (`package-compatibility-analyst`) and plan explicit native replacements or sidecar integrations.

5. **Persist the migration plan**
   Write `.laravel-migrate/plans/<go|rust>/migration-plan.md` and `plan.json` containing:
   - Exact source and target paths + detected framework version
   - Dependency-ordered feature backlog with `behaviour_contract` IDs, required parity checks, and mapped target skills
   - Deployment & cutover considerations
   Update `.laravel-migrate/state.json` via `state_manager.py`.
