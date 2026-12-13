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

## Verification Gates (Scope All Outputs to `--target <go|rust>`)

1. **Native Build, Format, Lint, Tests, Security Scan & PHP Independence**
   ```bash
   python3 <plugin-root>/engine/target-adapters/adapter.py run-gates --workspace . --target <target_path> --kind <go|rust> --output .laravel-migrate/verification/<go|rust>/native-gates.json
   python3 <plugin-root>/engine/target-adapters/security_scan.py --target <target_path> --kind <go|rust> --audit-inventory .laravel-migrate/audit/inventory.json --workspace . --output .laravel-migrate/verification/<go|rust>/security-scan.json
   python3 <plugin-root>/engine/target-adapters/adapter.py check-php-independence --target <target_path>
   python3 <plugin-root>/engine/checkpoint-manager/state_manager.py check-target-drift --workspace . --kind <go|rust> --fail-closed
   python3 <plugin-root>/engine/checkpoint-manager/state_manager.py lock-status --workspace .
   ```

2. **Behavioural Contract, 3-Way Runtime & Shadow Replay** (against isolated local target server / CLI)
   - Replay captured HTTP, workflow, and CLI contracts:
     ```bash
     python3 <plugin-root>/engine/differential-runner/runner.py --contracts-dir .laravel-migrate/contracts --target-url <target_url> --output .laravel-migrate/verification/<go|rust>/differential-results.json
     ```
   - Synthesize & run live 3-way (`PHP == Go == Rust` + mid-session switching) or read-only shadow replay when PHP and target runtimes run side-by-side:
     ```bash
     python3 <plugin-root>/engine/behaviour-capture/capture.py synth-three-way --audit-dir .laravel-migrate/audit --output .laravel-migrate/contracts/three-way-spec.json
     python3 <plugin-root>/engine/differential-runner/runner.py --three-way --php-url <php_url> --go-url <go_url> --rust-url <rust_url> --handoff-file .laravel-migrate/contracts/three-way-spec.json --output .laravel-migrate/verification/three-way-parity.json
     ```

3. **Database Migration History, Fresh-DB Schema, Streaming & Delta Parity** (isolated clones only)
   - Verify historical PHP migrations are replicated in chronological order and match applied `migrations` table rows:
     ```bash
     python3 <plugin-root>/scripts/compare-database.py compare-migrations --source-dir <source_path> --target-dir <target_path> --output .laravel-migrate/verification/<go|rust>/migration-history.json
     python3 <plugin-root>/scripts/compare-database.py compare-applied-migrations --source <src_before.json> --target <tgt_before.json> --source-dir <source_path> --output .laravel-migrate/verification/<go|rust>/applied-migrations.json
     ```
   - Capture JSON snapshots (`scripts/capture-database.py snapshot-sqlite|snapshot-pgsql|snapshot-mysql` or `scripts/snapshot-database.sh sqlite|pgsql-json|mysql-json`, or DDL SQL via `pgsql`/`mysql`) and compare schemas/transitions:
     ```bash
     python3 <plugin-root>/scripts/compare-database.py compare-all \
       --source-before <src_before.json> --source-after <src_after.json> \
       --target-before <tgt_before.json> --target-after <tgt_after.json> \
       --output .laravel-migrate/verification/<go|rust>/database-parity.json
     ```
   - For large tables, run bounded-memory keyset streaming comparison (`compare-database.py compare-stream`).

4. **State Compatibility Boundaries, Coexistence & Deployment Readiness**
   - Register trusted probe manifest and run forward and rollback state compatibility probes (`state.database_records`, `state.sessions_and_auth`, `state.queues_and_events`, etc.):
     ```bash
     python3 <plugin-root>/engine/checkpoint-manager/state_manager.py register-probe-manifest --workspace . --file <test-manifest.json>
     python3 <plugin-root>/engine/checkpoint-manager/state_manager.py run-state-probe --workspace . --target <go|rust> --boundary-id <boundary_id> -- <go test -json ./...|cargo test|php artisan test>
     python3 <plugin-root>/engine/checkpoint-manager/state_manager.py run-state-probe --workspace . --target <go|rust> --boundary-id <boundary_id> --rollback -- <rollback_probe_cmd>
     ```
   - Record observed probe findings (`verify-state`) matching actual probe output (`<observed_status>`: `unverified`, `partially_verified`, `verified`, or `failed`); keep boundary approval unset here (`approved: false` until Step 5 human review):
     ```bash
     python3 <plugin-root>/engine/checkpoint-manager/state_manager.py verify-state \
       --workspace . --target <go|rust> --boundary-id <boundary_id> \
       --strategy <preserve|transform|drain|bridge|invalidate_with_approval> \
       --implementation-status <pending|implemented|failed> \
       --verification-status <observed_status> \
       --evidence-artifact .laravel-migrate/verification/<go|rust>/<probe>.json
     python3 <plugin-root>/engine/deployment-generator/generator.py verify --target <target_path> --audit-inventory .laravel-migrate/audit/inventory.json --output .laravel-migrate/verification/<go|rust>/deployment-check.json
     ```
     Include rollback proof (`--rollback-artifact .laravel-migrate/verification/<go|rust>/<rollback-probe>.json` and rollback verification flag) only if the dedicated `--rollback` probe exited `0`. Inspect `<target_path>/deployment/cutover-checklist.md` and `rollback.md` before any cutover window.

5. **Aggregate Final Parity Report, Compatibility Ledger & Explicit Developer Approval**
   ```bash
   python3 <plugin-root>/engine/reporting/parity_report.py --workspace . --target <go|rust> --update-state
   ```
   Review `.laravel-migrate/reports/parity-report.md` (`compatibility-ledger.json`, `switch_readiness`, `dual_target_summary`, and all probe/rollback artifacts) with the developer. Stop here and wait for explicit developer sign-off (recording reviewer identity once confirmed) before approving state boundaries or executing any production cutover or deployment.
