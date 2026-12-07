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
- Verify developer approval & scope gate before touching target code:
  ```bash
  python3 <plugin-root>/engine/checkpoint-manager/state_manager.py check-plan-gate --workspace . --target <go|rust>
  ```
- **Out-of-plan change protocol**: If implementation reveals any new package, feature, schema change, or architectural deviation not in `plan.json`, STOP, record it as pending (`state_manager.py propose-scope-change --workspace . --kind <...> --item <...> --reason <...>`), inform the user, and confirm (`--confirm`) before editing target files.
- If `<plugin-root>/engine` is not adjacent to this skill (e.g. `npx skills add`), resolve `LARAVEL_MIGRATE_ROOT` via `$LARAVEL_MIGRATE_ROOT` or `~/.local/share/laravel-migrate`.
- Check for source drift before starting: `python3 <plugin-root>/engine/checkpoint-manager/state_manager.py check-drift --workspace .`
- **Never modify PHP source files.**
- **Never overwrite existing target implementations** without inspecting via `adapter.py inspect` and merging carefully.
- **Never write to a production database.**

## Execution Loop (Per Feature Slice)

1. **Select next dependency-ready feature** from `.laravel-migrate/plans/<target>/plan.json`.
2. **Load native target guidance**:
   - Read `<target_path>/AGENTS.md` and the full `SKILL.md` for every mapped skill in `<target_path>/.agents/skills/`.
   - Re-read version-matched framework docs inside `<target_path>` whenever an API is uncertain.
   - Persist per-feature instruction evidence before/after writing each slice:
     ```bash
     python3 <plugin-root>/engine/checkpoint-manager/state_manager.py record-framework-evidence --workspace . --target <go|rust> --feature <feature_id> --framework <laravel-go|laravel-rust> --framework-version <ver> --instruction AGENTS.md --instruction "<skill>/SKILL.md" --reviewed
     python3 <plugin-root>/engine/checkpoint-manager/state_manager.py begin-feature --workspace . --target <go|rust> --feature <feature_id> --step implement
     ```
3. **Implement a complete vertical slice** following `<plugin-root>/targets/<go|rust>/architecture-rules.md` and `<plugin-root>/references/pragmatic-solid.md`:
   - When implementing `database_migrations` (priority 1), read the target's `database-and-models` skill and replicate all historical PHP migrations from `.laravel-migrate/audit/database.json` (`migration_history` and any squashed `schema_dump_tables`) into target `database/migrations/` in exact chronological order, preserving migration IDs/timestamps (`YYYY_MM_DD_NNNNNN_name`) so fresh `laravel migrate` builds the identical schema and existing production databases seamlessly accept new migrations.
   - Optionally bootstrap schema-faithful models, CRUD handlers (`Index`/`Show`/`Store`/`Update`/`Destroy` with `$hidden`/`$visible`/`SoftDeletes`/pagination/tenant scoping), Sanctum middleware, crypto/webhook/policy helpers, and async stubs via safe staged code generation (never overwriting developer-edited files without `--allow-overwrite`):
     ```bash
     python3 <plugin-root>/engine/target-adapters/scaffold_target.py generate-from-audit --audit-dir .laravel-migrate/audit --target <target_path> --kind <go|rust>
     ```
     Review staged diffs under `.laravel-migrate/generated/<go|rust>/` and implement custom domain logic for any non-CRUD routes listed in `route-mapping.json`.
   - Routes, resource handlers, request validation, authorization policies, domain operations/services, models, migrations/schema bindings, jobs/events, and frontend pages.
4. **Write native feature tests** using target framework test utilities (`tests.New(t)` in Go, `#[laravel::test]` in Rust, subsystem fakes).
5. **Run native quality gates & PHP independence check**:
   ```bash
   python3 <plugin-root>/engine/target-adapters/adapter.py run-gates --workspace . --target <target_path> --kind <go|rust>
   python3 <plugin-root>/engine/target-adapters/adapter.py check-php-independence --target <target_path>
   ```
6. **Generate deployment configuration** (once core features are implemented):
   ```bash
   python3 <plugin-root>/engine/deployment-generator/generator.py generate --target <target_path> --kind <go|rust> --app-name <app_name> --audit-db .laravel-migrate/audit/database.json --audit-inventory .laravel-migrate/audit/inventory.json
   ```
7. **Checkpoint progress**:
   ```bash
   python3 <plugin-root>/engine/checkpoint-manager/state_manager.py complete-feature --workspace . --target <go|rust> --feature <feature_id> --step implement --status implemented
   ```
   Do **not** mark a feature `verified` until `/laravel-migrate:verify --target=<go|rust>` confirms behavioural and database parity.
