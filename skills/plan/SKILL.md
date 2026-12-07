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
- **Standalone (`skills.sh`) resolution**: If `<plugin-root>/engine` is not adjacent to this skill, resolve `LARAVEL_MIGRATE_ROOT` from `$LARAVEL_MIGRATE_ROOT` or `~/.local/share/laravel-migrate` (cloning `https://github.com/devravik/laravel-migrate.git` there if missing).

## Execution Steps

1. **Detect or prepare the target application**
   - **Case A (Existing target detected)**: Verify official Laravel Go/Rust identity via `engine/project-discovery/discover.py` and inventory existing files via `engine/target-adapters/adapter.py inspect --target <target_path> --kind <go|rust>` so existing work is preserved.
   - **Case B (No target exists)**: Propose the sibling path (`../<app>-go` or `../<app>-rust`). With user confirmation, initialize it using `laravel new <name> --go` or `--rust`, then register it via `state_manager.py set-target`.

2. **Bootstrap Framework Intelligence (Mandatory)**
   Never guess target framework APIs from PHP Laravel or memory. Run:
   ```bash
   python3 <plugin-root>/engine/framework-intelligence/discover.py --target <target_path> --kind <go|rust> --output .laravel-migrate/framework-intelligence/<go|rust>
   ```
   Read `<target_path>/AGENTS.md`, `<target_path>/.agents/skills/*/SKILL.md`, `<plugin-root>/skills/plan/references/<go|rust>-capabilities.md`, and `<plugin-root>/targets/<go|rust>/{discovery,architecture-rules}.md`.

3. **Dynamic capability-driven package discovery & deterministic verification (Planning Time)**
   Do **not** rely on stale initial audit guesses or install any packages yet (`go.mod` / `Cargo.toml` remain untouched until plan approval). Inspect actual PHP usage & capability briefs:
   ```bash
   python3 <plugin-root>/engine/source-analysis/package_advisor.py --packages .laravel-migrate/audit/packages.json --source <source_path> --framework-intel .laravel-migrate/framework-intelligence/<go|rust> --emit-discovery-briefs
   ```
   Research current Go (`pkg.go.dev`, `proxy.golang.org`, GitHub) and Rust (`crates.io`, `docs.rs`, GitHub) candidates by **required capability** (either directly or via the `package-compatibility-analyst` subagent; hierarchy: framework capability -> maintained ecosystem library -> native stdlib implementation -> sidecar/isolated boundary -> defer) and save any curated candidates to `.laravel-migrate/plans/<go|rust>/candidates.json` (`{"vendor/pkg": {"<go|rust>": [{"package": "...", "purpose": "..."}]}}`).

4. **Generate deterministic plan, verify candidates & persist reproducible discovery evidence**
   ```bash
   python3 <plugin-root>/engine/migration-planner/planner.py \
     --workspace . \
     --audit-dir .laravel-migrate/audit \
     --framework-intel .laravel-migrate/framework-intelligence/<go|rust> \
     --contracts-dir .laravel-migrate/contracts \
     --target <go|rust> \
     --target-path <target_path> \
     --discover --check-versions \
     --output .laravel-migrate/plans/<go|rust>
   ```
   (Pass `--candidates .laravel-migrate/plans/<go|rust>/candidates.json` if LLM candidates were curated; omit `--discover`/`--check-versions` only if offline, in which case unverified packages stay explicitly marked `unverified`.) This writes `.laravel-migrate/plans/<go|rust>/package-discovery-evidence.json`, `plan.json` (with `package_discovery_diff` vs initial audit), and `migration-plan.md`, refining Stage B target-native designs with `laravel-go-specialist` / `laravel-rust-specialist` and `database-analyst`.

5. **Confirm database continuity, migration history, data compatibility, package decisions & developer approval**
   - Ensure existing tables, columns, keys, precision, polymorphic `*_type` discriminators, `encrypted` casts, `$2y$`/Sanctum auth formats, and `SoftDeletes` scoping (`data_compatibility` in `inventory.json`) are preserved AND the priority-1 `database_migrations` plan replicates every chronological PHP migration (`migration_history` in `.laravel-migrate/audit/database.json`) using the target's `database-and-models` skill (`references/database-equivalence.md`).
   - Present every planned feature, verified Go/Rust candidate (version, release recency, license, OSV.dev advisory check, repository URL, and 10-criteria compatibility matrix), or native/sidecar fallback recommendation to the developer. Any package missing live evidence must be flagged `unverified`.
   - **Mandatory Sign-Off Gate**: Once the developer confirms the plan and package choices, lock approval before implementation (and before running `go get` or `cargo add`):
     ```bash
     python3 <plugin-root>/engine/checkpoint-manager/state_manager.py approve-plan --workspace . --target <go|rust> --decisions-file .laravel-migrate/plans/<go|rust>/decisions.json
     ```
     (Or supply repeatable `--decision "<vendor/pkg>=<chosen_strategy>"` for every package listed in `decisions_required_packages` in `plan.json`; approvals are stored independently per target in `plan_approvals[<target>]`.)
