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
- If `<plugin-root>/engine` is not adjacent to this skill (e.g. `npx skills add`), resolve `LARAVEL_MIGRATE_ROOT` via `$LARAVEL_MIGRATE_ROOT` or `~/.local/share/laravel-migrate`.
- **Database safety**: Execute verification only against isolated test databases or cloned baselines-never against production.
- **Honest status reporting**: Classify every feature and gate strictly as `verified`, `partially_verified`, `unverified`, `blocked`, or `failed`. Never skip a failed check silently.

## Verification Gates

1. **Native Build, Format, Lint, Tests, Security Scan & PHP Independence**
   ```bash
   python3 <plugin-root>/engine/target-adapters/adapter.py run-gates --target <target_path> --kind <go|rust> --output .laravel-migrate/verification/native-gates.json
   python3 <plugin-root>/engine/target-adapters/security_scan.py --target <target_path> --kind <go|rust> --output .laravel-migrate/verification/security-scan.json
   python3 <plugin-root>/engine/target-adapters/adapter.py check-php-independence --target <target_path>
   ```

2. **Behavioural Contract Differential Replay** (against isolated local target server / CLI)
   ```bash
   python3 <plugin-root>/engine/differential-runner/runner.py --contracts-dir .laravel-migrate/contracts --target-url <target_url> --output .laravel-migrate/verification/differential-results.json
   ```

3. **Database Migration History, Fresh-DB Schema & Delta Parity** (isolated clones only)
   - Verify historical PHP migrations are replicated in chronological order and match applied `migrations` table rows:
     ```bash
     python3 <plugin-root>/scripts/compare-database.py compare-migrations --source-dir <source_path> --target-dir <target_path> --output .laravel-migrate/verification/migration-history.json
     python3 <plugin-root>/scripts/compare-database.py compare-applied-migrations --source <src_before.json> --target <tgt_before.json> --source-dir <source_path> --output .laravel-migrate/verification/applied-migrations.json
     ```
   - Capture baseline & post-action snapshots with `scripts/snapshot-database.sh` or `scripts/capture-database.py` (including running target `laravel migrate` on an isolated fresh test DB and comparing via `compare-schemas`).
   - Compare schemas and transitions in one step:
     ```bash
     python3 <plugin-root>/scripts/compare-database.py compare-all \
       --source-before <src_before.json> --source-after <src_after.json> \
       --target-before <tgt_before.json> --target-after <tgt_after.json> \
       --output .laravel-migrate/verification/database-parity.json
     ```

4. **Deployment Readiness & Cutover Audit**
   ```bash
   python3 <plugin-root>/engine/deployment-generator/generator.py verify --target <target_path> --audit-inventory .laravel-migrate/audit/inventory.json --output .laravel-migrate/verification/deployment-check.json
   ```
   Inspect `<target_path>/deployment/cutover-checklist.md` and `rollback.md` before any cutover window.

5. **Aggregate Final Parity Report & Reconcile State**
   ```bash
   python3 <plugin-root>/engine/reporting/parity_report.py --workspace . --update-state
   ```
   Review `.laravel-migrate/reports/parity-report.md` and require explicit developer approval before any production cutover or deployment.
