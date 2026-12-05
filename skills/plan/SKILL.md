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
- **Standalone (`skills.sh`) resolution**: If `<plugin-root>/engine` is not adjacent to this skill, resolve `LARAVEL_MIGRATE_ROOT` from `$LARAVEL_MIGRATE_ROOT` or `~/.local/share/laravel-migrate` (cloning `https://github.com/devravik/laravel-migration.git` there if missing).

## Execution Steps

1. **Detect or prepare the target application**
   - **Case A (Existing target detected)**: Verify official Laravel Go/Rust identity via `engine/project-discovery/discover.py` and inventory existing files via `engine/target-adapters/adapter.py inspect --target <target_path> --kind <go|rust>` so existing work is preserved.
   - **Case B (No target exists)**: Propose the sibling path (`../<app>-go` or `../<app>-rust`). With user confirmation, initialize it using `laravel new <name> --go` or `--rust`, then register it via `state_manager.py set-target`.

2. **Bootstrap Framework Intelligence (Mandatory)**
   Never guess target framework APIs from PHP Laravel or memory. Run:
   ```bash
   python3 <plugin-root>/engine/framework-intelligence/discover.py --target <target_path> --kind <go|rust> --output .laravel-migrate/framework-intelligence/<go|rust>
   ```
   Read `<target_path>/AGENTS.md`, `<target_path>/.agents/skills/*/SKILL.md`, `skills/plan/references/<go|rust>-capabilities.md`, and `targets/<go|rust>/{discovery,architecture-rules}.md`.

3. **Generate deterministic plan & package compatibility matrix**
   ```bash
   python3 <plugin-root>/engine/migration-planner/planner.py \
     --audit-dir .laravel-migrate/audit \
     --framework-intel .laravel-migrate/framework-intelligence/<go|rust> \
     --contracts-dir .laravel-migrate/contracts \
     --target <go|rust> \
     --target-path <target_path> \
     --output .laravel-migrate/plans/<go|rust>
   ```
   Review `.laravel-migrate/plans/<go|rust>/plan.json` and `migration-plan.md`, refining Stage B target-native designs with `laravel-go-specialist` / `laravel-rust-specialist` and `database-analyst`.

4. **Confirm database continuity, migration history, data compatibility, package decisions & developer approval**
   - Ensure existing tables, columns, keys, precision, polymorphic `*_type` discriminators, `encrypted` casts, `$2y$`/Sanctum auth formats, and `SoftDeletes` scoping (`data_compatibility` in `inventory.json`) are preserved AND the priority-1 `database_migrations` plan replicates every chronological PHP migration (`migration_history` in `.laravel-migrate/audit/database.json`) using the target's `database-and-models` skill (`references/database-equivalence.md`).
   - Present every planned feature, Go/Rust alternative package (with latest checked version), and fallback recommendation (custom native build vs. sidecar vs. defer) to the developer.
   - **Mandatory Sign-Off Gate**: Once the developer confirms the plan and package choices, lock approval before implementation:
     ```bash
     python3 <plugin-root>/engine/checkpoint-manager/state_manager.py approve-plan --workspace . --target <go|rust> --decision "<vendor/pkg>=<chosen_strategy>"
     ```
