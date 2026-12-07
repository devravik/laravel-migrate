# Laravel Migrate - Implementation Roadmap

This roadmap tracks pending improvements and hardening items after the initial M1–M6 foundation, ordered by priority so each item can be implemented, tested, and committed cleanly one by one.

---

## Completed Foundation (M1–M6)

- [x] **M1**: Multi-agent plugin manifests (`plugin.json`, `.claude-plugin/plugin.json`, `gemini-extension.json`, `AGENTS.md`, `GEMINI.md`, `rules/AGENTS.md`, `.agents/skills`), workspace/project discovery, static Laravel PHP audit, persistent `.laravel-migrate/` state, and source drift detection.
- [x] **M2**: Framework Intelligence discovery (`version.json`, `AGENTS.md`, `.agents/skills/`, doc references, baseline commands).
- [x] **M3**: Action contract store, static + live HTTP behaviour capture, SQLite schema/delta comparator, and differential HTTP replay runner.
- [x] **M4–M5**: Dependency-ordered migration planner, package compatibility classification, existing target reconciliation, PHP runtime independence checks, and native Go/Rust quality gate runner.
- [x] **M6**: Deployment artifact generator (`Dockerfile`, `docker-compose.yml`, `production.env.example`, systemd unit, worker/scheduler configs, `rollback.md`), readiness verifier, and parity report aggregator.

---

## Pending Improvements (Next Up)

### 1. Real-World Validation Against Live `laravel new --go` & `laravel new --rust` Apps
- **Status**: `[x]` Completed - validated against real `laravel new --go` (`go.laravel.com v0.2.0`) and `laravel new --rust` (`laravel-rust 0.2`) outputs (`Laravel CLI 0.4.0`), fixed `go.laravel.com` detection, clean command extraction, `upgrading` skill mapping, and `os.walk` pruning in `check_php_independence`.
- **Priority**: High
- **Target Files**:
  - `engine/project-discovery/discover.py`
  - `engine/framework-intelligence/discover.py`
  - `engine/target-adapters/adapter.py`
  - `tests/` (live/fixture verification tests)
- **Scope**:
  - Scaffold real sample apps using `laravel new` (`--php`, `--go`, `--rust`) in an isolated temp/scratch workspace.
  - Inspect exact `go.mod`, `Cargo.toml`, directory structures, `AGENTS.md`, and `.agents/skills/*/SKILL.md` produced by the installed `laravel` CLI.
  - Fix any signature, module/crate name, or skill-mapping mismatches in `discover.py` and `adapter.py`.
- **Acceptance Criteria**:
  - `discover.py` verifies real `laravel new --go` and `laravel new --rust` projects with 100% accuracy.
  - `framework-intelligence/discover.py` extracts exact versions, skills, and commands cleanly.

### 2. PostgreSQL & MySQL Schema + Row-Delta Parity Support
- **Status**: `[x]` Completed - added `parse_sql_ddl_schema` (PostgreSQL `pg_dump` & MySQL `mysqldump`), `snapshot_postgres`, `snapshot_mysql`, `parse-ddl` CLI, and `--output` support on `compare-schemas` / `compare-deltas`.
- **Priority**: High
- **Target Files**:
  - `engine/database-comparator/compare_database.py`
  - `scripts/snapshot-database.sh`
  - `scripts/compare-database.py`
  - `tests/test_m3_contracts_db_and_replay.py`
- **Scope**:
  - Add normalized schema extraction for PostgreSQL (`pg_dump --schema-only` / `information_schema` via `psql`) and MySQL (`mysqldump --no-data` / `information_schema` via `mysql`).
  - Add row-level snapshot & delta comparison support for Postgres/MySQL isolated test clones (JSON export via `psql` / `mysql` CLI with zero external Python driver dependencies).
  - Add `--output` flag to `compare-schemas` and `compare-deltas` to emit `.laravel-migrate/verification/database-parity.json` directly for `parity_report.py`.
- **Acceptance Criteria**:
  - Normalized schema comparison and delta diffing work for SQLite, PostgreSQL DDL/exports, and MySQL DDL/exports with unit tests covering all three.

### 3. Deeper Laravel PHP Introspection (`php artisan` Integration)
- **Status**: `[x]` Completed - added grouped/prefixed/middleware route parsing, `Route::resource` / `apiResource` expansion, FormRequest rules, Policy abilities, Eloquent model details, and optional read-only `--run-artisan` (`php artisan route:list --json`) with clean static fallback.
- **Priority**: High
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
  - `engine/behaviour-capture/capture.py`
  - `tests/test_discovery_and_audit.py`
- **Scope**:
  - Add optional read-only `--run-artisan` mode in `audit_laravel.py` executing `php artisan route:list --json` and `php artisan model:show --json` (when `php` and `vendor/` are available) with safe static fallback.
  - Improve static PHP fallback to expand `Route::prefix(...)->group(...)`, `Route::middleware(...)`, and `Route::resource` / `apiResource` routes, plus extract FormRequest validation rules and Policy abilities.
- **Acceptance Criteria**:
  - Grouped and resource routes, middleware, and model/table metadata are accurately inventoried both statically and via `artisan`.

### 4. Multi-Step Authenticated Flows, Side Effects & CLI Parity
- **Status**: `[x]` Completed - added shared `HttpSessionClient` with `CookieJar` + template variable extraction (`json:`/`header:`/`cookie:`), `workflow` contracts, `X-Dispatched-Jobs`/`_meta` side-effect parity checks, and `cli` capture & replay parity.
- **Priority**: High
- **Target Files**:
  - `engine/contract-store/contracts.py`
  - `engine/behaviour-capture/capture.py`
  - `engine/differential-runner/runner.py`
  - `tests/test_m3_contracts_db_and_replay.py`
- **Scope**:
  - Support cookie-jar / session + CSRF / Bearer token login setup steps before capturing/replaying protected routes (`401` unauthenticated vs `403` unauthorized vs `200` authorized).
  - Support scenario-level side-effect assertions (queued job counts/names, emitted events, outbound emails) and Artisan vs. `laravel <cmd>` CLI output/exit-code parity.
- **Acceptance Criteria**:
  - End-to-end test verifies multi-step authenticated flow (`login -> protected endpoint -> logout`) and CLI parity against mock/local servers.

### 5. CLI Consistency & Seamless `/laravel-migrate:verify` Aggregation
- **Status**: `[x]` Completed - added `--output` flags to `adapter.py run-gates` and `generator.py verify`, added `compare-all` in `compare_database.py`, added `--update-state` reconciliation in `parity_report.py`, and updated `skills/verify/SKILL.md`.
- **Priority**: Medium
- **Target Files**:
  - `engine/target-adapters/adapter.py`
  - `engine/database-comparator/compare_database.py`
  - `engine/reporting/parity_report.py`
  - `skills/verify/SKILL.md`
- **Scope**:
  - Add `--output` options to `adapter.py run-gates` and `compare_database.py` so artifacts save atomically without shell redirection pitfalls.
  - Have `parity_report.py` reconcile feature statuses directly into `.laravel-migrate/state.json` when requested (`--update-state`).
- **Acceptance Criteria**:
  - Running `/laravel-migrate:verify` commands produces all JSON inputs cleanly and updates `parity-report.{json,md}` and `state.json`.

### 6. Standalone `skills.sh` (`npx skills add`) Portability
- **Status**: `[x]` Completed - added `scripts/resolve-engine.sh`, standalone `LARAVEL_MIGRATE_ROOT` fallback instructions in all 4 `SKILL.md` files, and `skills.sh` documentation in `README.md`.
- **Priority**: Medium
- **Target Files**:
  - `skills/{audit,plan,migrate,verify}/SKILL.md`
  - `scripts/` / `README.md`
- **Scope**:
  - Ensure skills installed standalone via `npx skills add devravik/laravel-migrate` gracefully locate or bootstrap the `laravel-migrate` engine/scripts if `<plugin-root>/engine` is not adjacent to the copied `SKILL.md` directory.
  - Document both plugin installation and `npx skills add` workflow clearly.
- **Acceptance Criteria**:
  - Skills provide deterministic fallback instructions when invoked outside a full plugin directory.

### 7. GitHub Actions CI & Remote Release
- **Status**: `[x]` Completed - added `.github/workflows/ci.yml` (`bash -n` + `unittest`), pushed `main` to `origin`, and verified `npx skills add devravik/laravel-migrate --list`.
- **Priority**: Medium
- **Target Files**:
  - `.github/workflows/ci.yml`
  - `README.md`
- **Scope**:
  - Add CI workflow running `python3 -m unittest discover -s tests -p "test_*.py" -v`, JSON/TOML validation, and shell script syntax checks (`bash -n`).
  - Push local commits (`main`) to `git@github.com:devravik/laravel-migrate.git` and verify public `skills.sh` discovery (`npx skills add devravik/laravel-migrate --list`).
- **Acceptance Criteria**:
  - CI passes on `main`, and `skills.sh` / `npx skills add` resolves all skills cleanly.

### 8. Static Security & Pragmatic SOLID Target Scanner + Hermes Plugin Wrapper
- **Status**: `[x]` Completed - added `engine/target-adapters/security_scan.py` (wired into `skills/verify/SKILL.md`), Hermes native plugin wrapper (`hermes/plugin.yaml`, `hermes/__init__.py`, `scripts/install-agents.sh`), and unit tests.
- **Priority**: Low
- **Target Files**:
  - `engine/target-adapters/security_scan.py` (new)
  - `plugin.yaml` / `__init__.py` (optional Hermes native plugin wrapper)
- **Scope**:
  - Deterministic target code scanner flagging raw SQL string interpolation, unparameterized queries, hardcoded secrets, or routes missing auth/policy middleware.
  - Optional Hermes native Python plugin wrapper (`plugin.yaml` + `register(ctx)`) if direct runtime tool hooks are desired beyond `AGENTS.md` + `SKILL.md`.
- **Acceptance Criteria**:
  - Scanner catches sample Go/Rust security anti-patterns in unit tests with zero false positives on clean parameterized code.

---

## Phase 2 - Complete Subsystem Coverage

### 9. Deep Laravel PHP Subsystem Audit (`audit_laravel.py`)
- **Status**: `[x]` Completed - added deterministic audit extraction for console command signatures, schedules, mails, notification channels, Blade views, inbound/outbound webhooks, Gates/roles/inline route auth middleware, observers, event-listener bindings, job queues, broadcast channels, and storage disks.
- **Priority**: High
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
  - `tests/test_discovery_and_audit.py`
- **Scope**:
  - **Console Commands**: Parse `$signature` and `$description` across `app/Console/Commands/*.php`.
  - **Schedulers**: Parse `routes/console.php` and `app/Console/Kernel.php` (`Schedule::command`, `Schedule::job`, `$schedule->command`, `$schedule->job`, frequencies, `withoutOverlapping`, `onOneServer`).
  - **Mails & Notifications**: Extract `ShouldQueue`, subjects/views from `app/Mail/*.php`, `via()` channels (`mail`, `database`, `broadcast`, `slack`) from `app/Notifications/*.php`, and inventory `resources/views/**/*.blade.php`.
  - **Webhooks**: Detect inbound webhook routes/controllers/signature verification (`hash_hmac`, webhook middleware) and outbound webhook dispatchers.
  - **Roles, Permissions & Gates**: Extract `Gate::define` / `Gate::before` in `app/Providers/**/*.php`, inline `->middleware('can:...')` on single routes, and `HasRoles` / `assignRole` / `givePermissionTo` usage.
  - **Events, Listeners, Observers, Broadcast Channels & Storage**: Map event-listener bindings, `app/Observers/*.php`, `routes/channels.php` (`Broadcast::channel`), and `config/filesystems.php` disks.
- **Acceptance Criteria**:
  - All subsystem details are deterministically emitted into `inventory.json` and summarized in `audit-report.md` without modifying source PHP files.

### 10. Subsystem-Aware Migration Planner & Expanded Package Registry (`planner.py`)
- **Status**: `[x]` Completed - expanded `KNOWN_PACKAGE_CAPABILITIES`, included all subsystem files in planning, and added explicit dependency-ordered feature plans for `roles_permissions`, `console`, `scheduler`, `notifications_mail`, `webhooks`, `broadcasting`, and `storage`.
- **Priority**: High
- **Target Files**:
  - `engine/migration-planner/planner.py`
  - `tests/test_m4_m6_planner_adapters_and_deployment.py`
- **Scope**:
  - Include `commands`, `mail`, `notifications`, `observers`, `middleware`, `schedules`, `gates`, `channels`, and `webhooks` in `planner.py` source matching and dedicated target feature entries (`console`, `scheduler`, `notifications_mail`, `webhooks`, `roles_permissions`, `broadcasting`, `storage`).
  - Map each subsystem to the target's discovered native skills (`queues-and-workflows`, `auth-and-authorization`, `database-and-models`, etc.) and native Go/Rust file layouts.
  - Expand `KNOWN_PACKAGE_CAPABILITIES` for common Laravel ecosystem packages (`spatie/laravel-webhook-*`, `laravel/scout`, `laravel/socialite`, `laravel/reverb`, `spatie/laravel-activitylog`).
- **Acceptance Criteria**:
  - `plan.json` and `migration-plan.md` include all discovered non-HTTP subsystems with target skill mappings and layout hints.

### 11. Subsystem Contracts & Side-Effect Parity (`capture.py` & `runner.py`)
- **Status**: `[x]` Completed - added auto-synthesized `cli` contracts in `from-audit`, mail/notification/webhook side-effect assertions, and HMAC-SHA256 webhook request signing via `secret_env`.
- **Priority**: High
- **Target Files**:
  - `engine/behaviour-capture/capture.py`
  - `engine/differential-runner/runner.py`
  - `tests/test_m3_contracts_db_and_replay.py`
- **Scope**:
  - Auto-synthesize `cli` contracts in `capture.py from-audit` for discovered Artisan commands.
  - Extend side-effect capture & replay assertions to cover dispatched mails, notifications, and outbound webhooks (`X-Dispatched-Mails`, `X-Dispatched-Notifications`, `X-Dispatched-Webhooks`, `_meta`).
  - Add HMAC-SHA256 webhook signature helper (`sign_hmac_sha256`) for capturing/replaying signed inbound webhook contracts cleanly.
- **Acceptance Criteria**:
  - End-to-end tests verify auto-synthesized CLI contracts, mail/notification/webhook side-effect assertions, and HMAC-SHA256 signed webhook capture/replay.

### 12. Schedule-Aware Deployment & Subsystem Security Checks (`generator.py` & `security_scan.py`)
- **Status**: `[x]` Completed - enriched `generator.py` with `--audit-inventory` (`cron` schedule comments, custom `--queue=` worker flags, S3/broadcast env keys), added constant-time webhook signature verification checks in `security_scan.py`, and updated `skills/migrate/SKILL.md`.
- **Priority**: Medium
- **Target Files**:
  - `engine/deployment-generator/generator.py`
  - `engine/target-adapters/security_scan.py`
  - `skills/migrate/SKILL.md`
  - `skills/verify/SKILL.md`
  - `tests/test_m4_m6_planner_adapters_and_deployment.py`
  - `tests/test_security_scanner_and_hermes.py`
- **Scope**:
  - Enrich `deployment/scheduler/cron` and `deployment/workers/worker.conf` comments/metadata with discovered schedules and queue names from `inventory.json`.
  - Add webhook/auth security checks in `security_scan.py` (flagging constant-time signature comparison omissions or non-constant-time `==` checks in Go/Rust webhook handlers).
  - Run full test suite, `claude plugin validate .`, `agy plugin validate .`, push to `origin/main`, and verify GitHub Actions CI passes.
- **Acceptance Criteria**:
  - All unit/integration tests and CI pass with complete subsystem coverage.

### 13. Historical Migration Timeline Replication & Dual-DB Verification
- **Status**: `[x]` Completed - added chronological PHP migration operation parser (`migration_history` & `effective_schema`) in `audit_laravel.py`, priority-1 `database_migrations` feature planning in `planner.py`, `verify_migration_history` / `compare-migrations` in `compare_database.py`, and updated `references/database-equivalence.md`, `agents/database-analyst.md`, and `skills/{plan,migrate,verify}/SKILL.md`.
- **Priority**: High
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
  - `engine/migration-planner/planner.py`
  - `engine/database-comparator/compare_database.py`
  - `references/database-equivalence.md`
  - `agents/database-analyst.md`
  - `skills/{plan,migrate,verify}/SKILL.md`
- **Scope**:
  - Capture every chronological PHP migration (`create`, `table`, `drop`, `rename`, column add/modify/drop/rename, constraints, indexes, FKs) and compute `effective_schema`.
  - Plan `database_migrations` as priority-1 replicating exact historical migration IDs so fresh `laravel migrate` yields identical schema and existing DB cutovers seamlessly accept new future migrations.
  - Verify migration history order/completeness via `compare-database.py compare-migrations`.
- **Acceptance Criteria**:
  - Chronological multi-migration timelines (create -> alter -> drop -> rename) produce accurate `effective_schema`, priority-1 plans, and `compare-migrations` passes/fails as expected.

### 14. Third-Party Package Advisor, Live Version Check & Informed Approval / Scope-Change Gates
- **Status**: `[x]` Completed - added `engine/source-analysis/package_advisor.py` (Go/Rust alternatives, `proxy.golang.org` & `crates.io` latest version lookup, and custom-implementation/sidecar recommendations), integrated into `audit_laravel.py` & `planner.py`, and enforced `approve-plan`, `propose-scope-change`, and `check-plan-gate` in `state_manager.py` and `hooks/scripts/safety-guard.py`.
- **Priority**: High
- **Target Files**:
  - `engine/source-analysis/package_advisor.py`
  - `engine/source-analysis/audit_laravel.py`
  - `engine/migration-planner/planner.py`
  - `engine/checkpoint-manager/state_manager.py`
  - `hooks/scripts/safety-guard.py`
  - `rules/AGENTS.md`, `AGENTS.md`, `agents/`, `skills/{audit,plan,migrate}/SKILL.md`
- **Scope**:
  - Audit third-party PHP packages, suggest Go/Rust alternatives with live available versions, and provide fallback recommendations when no 1:1 package exists.
  - Require developer plan & package approval (`approve-plan`) before target code implementation, and block/confirm any out-of-plan discovery (`propose-scope-change`) via `safety-guard.py`.
- **Acceptance Criteria**:
  - Missing package decisions block `approve-plan`; unapproved plans or pending scope changes block target edits in `safety-guard.py`.

---

## Phase 3 - Production Cutover, Cryptographic Parity & Deep Edge-Case Hardening

### 15. Production Data-Format & Cryptographic Compatibility Audit
- **Status**: `[x]` Completed - added `inspect_data_compatibility` & `$table->morphs` parsing in `audit_laravel.py`, `data_compatibility` safeguards & feature planning in `planner.py`, rules in `references/database-equivalence.md` & `skills/plan/SKILL.md`, and unit tests.
- **Priority**: Critical
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
  - `engine/migration-planner/planner.py`
  - `references/database-equivalence.md`
  - `skills/plan/SKILL.md`
  - `tests/test_discovery_and_audit.py`
- **Scope**:
  - Detect polymorphic relationships (`morphTo`, `morphMany`, `morphToMany`, `*_type` columns) and `Relation::enforceMorphMap` mappings so Go/Rust preserve exact PHP FQCN or morph-map discriminators in `notifications`, `model_has_roles`, `personal_access_tokens`, `media`, and custom tables.
  - Detect Eloquent `encrypted` / `encrypted:*` casts, `Crypt::encrypt*` usage, password hashing algorithms (`$2y$` bcrypt / Argon2id), Sanctum/Passport token patterns, `URL::temporarySignedRoute`, `SoftDeletes`, and PHP `serialize()` risk surfaces (database/Redis queues, sessions, cache).
  - Emit a structured `data_compatibility` inventory section and inject mandatory compatibility safeguards/tasks into `plan.json` and `migration-plan.md`.
- **Acceptance Criteria**:
  - Sample PHP app with polymorphic models, `encrypted` casts, `SoftDeletes`, and signed URLs produces accurate `data_compatibility` findings in `audit` and mandatory compatibility tasks in `plan.json`.

### 16. Deeper Config, Frontend Stack (Inertia / Livewire / Vite) & Query Audit
- **Status**: `[x]` Completed - added `inspect_config_frontend_and_queries`, balanced `Schedule::call` closure parsing, `livewire/livewire` + `tightenco/ziggy` package entries, planner Livewire/Inertia/rate-limiter/raw-SQL propagation, and unit tests.
- **Priority**: High
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
  - `engine/source-analysis/package_advisor.py`
  - `engine/migration-planner/planner.py`
  - `tests/test_discovery_and_audit.py`
- **Scope**:
  - Audit `config/{auth,queue,cors,sanctum,session,services}.php` and `bootstrap/app.php` (`withExceptions`, `withMiddleware`, `RateLimiter::for`).
  - Detect frontend protocols (**Inertia.js** `HandleInertiaRequests` / `Inertia::render`, **Livewire** components, **Vite** `vite.config.*` / `public/build/manifest.json`) and flag architectural choices via `package_advisor.py` + `decisions_required_packages`.
  - Inventory `database/seeders/*.php`, localization (`lang/`), scheduled closures (`Schedule::call`), and raw SQL / DB triggers / views / stored procedures (`DB::raw`, `whereRaw`, `CREATE TRIGGER`, `CREATE VIEW`).
- **Acceptance Criteria**:
  - Deep audit accurately extracts config policies, frontend stack classification (Inertia/Livewire/Blade/Vite), seeders, rate limiters, and raw SQL/trigger/view hazards without modifying source PHP files.

### 17. Strict Laravel JSON Serialization, Pagination & Header Parity (`runner.py`)
- **Status**: `[x]` Completed - added `parse_set_cookie_attributes` & `set_cookies` extraction in `contracts.py`, header/cookie/pagination/422-envelope capture in `capture.py`, nil-slice/`decimal`-precision/`422`/pagination/header/cookie assertions in `runner.py`, and unit tests.
- **Priority**: High
- **Target Files**:
  - `engine/contract-store/contracts.py`
  - `engine/behaviour-capture/capture.py`
  - `engine/differential-runner/runner.py`
  - `tests/test_m3_contracts_db_and_replay.py`
- **Scope**:
  - Add Laravel-specific differential checks to `runner.py`: detect `null` vs `[]` empty slice mismatches, string-formatted decimals vs floats (e.g. `"19.90"` vs `19.9`), timestamp format consistency, `422` validation envelope `{message, errors}`, and pagination envelope `{data, links, meta}` parity.
  - Capture and assert critical HTTP headers (`Content-Type`, `Cache-Control`, `Set-Cookie` attributes, CORS `Access-Control-Allow-*`, and `X-RateLimit-*` / `Retry-After`) in HTTP and workflow contracts.
- **Acceptance Criteria**:
  - Unit tests prove `runner.py` catches Go-style `null` vs `[]` slices, decimal formatting loss, missing `422` validation keys, and header mismatches while passing exact Laravel-equivalent JSON/headers.

### 18. Applied `migrations` Table Reconciliation & Reference Seeder Parity
- **Status**: `[x]` Completed - added `extract_applied_migrations`, `compare_applied_migrations`, and `compare-applied-migrations` CLI in `compare_database.py`, `reference_seeders` planning in `planner.py`, and unit tests.
- **Priority**: High
- **Target Files**:
  - `engine/database-comparator/compare_database.py`
  - `engine/migration-planner/planner.py`
  - `scripts/compare-database.py`
  - `tests/test_m3_contracts_db_and_replay.py`
- **Scope**:
  - Support snapshotting and comparing applied migration records from the live/cloned `migrations` table (SQLite, PostgreSQL, MySQL) so cutover verifies Go/Rust recognizes every previously applied PHP migration without re-running historical DDL.
  - Plan reference-data seeders (`roles`, `permissions`, settings/lookup tables) separately from test-only factories in `planner.py` with idempotency checks.
- **Acceptance Criteria**:
  - `compare-database.py` detects mismatched or unrecorded applied `migrations` rows on SQLite/Postgres/MySQL fixtures and confirms clean reconciliation when matched.

### 19. Pre-Cutover Drain Checklist & Observability Readiness (`generator.py` & `parity_report.py`)
- **Status**: `[x]` Completed - added `cutover-checklist.md` generation & observability verification in `generator.py`, optional cutover/security check aggregation in `parity_report.py`, updated `skills/verify/SKILL.md`, and unit tests.
- **Priority**: Medium-High
- **Target Files**:
  - `engine/deployment-generator/generator.py`
  - `engine/reporting/parity_report.py`
  - `skills/verify/SKILL.md`
  - `tests/test_m4_m6_planner_adapters_and_deployment.py`
- **Scope**:
  - Generate `deployment/cutover-checklist.md` tailored to audited queues, sessions, encrypted cookies/columns, `APP_KEY` / webhook HMAC secrets, and `/up` healthcheck / telemetry endpoints (`/metrics`, structured JSON request logs).
  - Verify cutover artifacts, secret/key parity placeholders, health endpoint coverage, and observability readiness inside `generator.py verify` and aggregate them cleanly in `parity_report.py`.
- **Acceptance Criteria**:
  - Deployment generator emits a complete, app-specific `cutover-checklist.md` and `generator.py verify` + `parity_report.py` validate cutover and observability readiness cleanly.

---

## Phase 4 - Enterprise Scale, API Fidelity, Media, Shadow Traffic & Test Parity

### 20. Eloquent API Resources, Serialization Modifiers & UUID/ULID Key Audit
- **Status**: `[x]` Completed - added `inspect_api_resources` and `$hidden`/`$visible`/`$appends`/`$with`/`key_strategy` extraction in `audit_laravel.py`, `api_serialization_contracts` in `planner.py`, and unit tests.
- **Priority**: High
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
  - `engine/migration-planner/planner.py`
  - `tests/test_discovery_and_audit.py`
- **Scope**:
  - Inventory `app/Http/Resources/**/*.php` (`JsonResource`, `ResourceCollection`, `toArray` keys, conditional `when()` / `whenLoaded()` hints).
  - Extract `$hidden`, `$visible`, `$appends`, `$with`, `HasUuids`, `HasUlids`, `$incrementing`, and `$keyType` across `app/Models/**/*.php`.
  - Flag hidden/leaked field hazards and API Resource response contracts in `plan.json` and `migration-plan.md`.
- **Acceptance Criteria**:
  - Audit reports Resource wire fields, `$hidden`/`$appends` serialization rules, and UUID/ULID key strategies accurately without modifying source PHP files.

### 21. Multi-Tenancy, Multi-DB Connections & Read/Write Splitting Audit
- **Status**: `[x]` Completed - added `inspect_tenancy_and_connections` in `audit_laravel.py`, `multi_tenancy` planning in `planner.py`, `tenant_scope_missing` advisory scan in `security_scan.py`, and unit tests.
- **Priority**: High
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
  - `engine/migration-planner/planner.py`
  - `engine/target-adapters/security_scan.py`
  - `tests/test_discovery_and_audit.py`
- **Scope**:
  - Parse `config/database.php` named connections (`mysql`, `pgsql`, read/write `sticky` hosts) and `DB::connection(...)` / model `$connection` overrides across `app/`.
  - Detect multi-tenancy patterns (`tenancy/tenancy`, `spatie/laravel-multitenancy`, `tenant_id` global scopes, subdomain tenant middleware) and surface tenant-isolation verification tasks in `plan.json`.
  - Flag un-scoped/suspicious tenant table access patterns cleanly when multi-tenancy is enabled.
- **Acceptance Criteria**:
  - Multi-DB connections, read/write splits, and multi-tenancy traits/scopes are extracted cleanly into `inventory.json` and `plan.json`.

### 22. Multipart Uploads, Binary/CSV/PDF Downloads & Broadcast Auth Contracts
- **Status**: `[x]` Completed - added RFC 7578 `multipart/form-data` encoding and SHA-256/byte-length tracking in `contracts.py`, download/CSV/`/broadcasting/auth` contract capture in `capture.py`, download/`Content-Disposition`/CSV-header verification in `runner.py`, and unit tests.
- **Priority**: Medium-High
- **Target Files**:
  - `engine/contract-store/contracts.py`
  - `engine/behaviour-capture/capture.py`
  - `engine/differential-runner/runner.py`
  - `tests/test_m3_contracts_db_and_replay.py`
- **Scope**:
  - Add `multipart/form-data` upload support (`files` field spec) in `HttpSessionClient.execute`.
  - Support binary/PDF/CSV download parity assertions (`Content-Disposition`, byte-length bounds, SHA-256 or CSV header row parity) and `/broadcasting/auth` channel handshake contracts.
- **Acceptance Criteria**:
  - Unit tests capture and replay multipart file uploads, binary/CSV downloads with `Content-Disposition` checks, and `/broadcasting/auth` contracts end-to-end.

### 23. PHPUnit / Pest Test-Case Inventory & 1:1 Coverage Mapping
- **Status**: `[x]` Completed - added `inspect_test_cases` (PHPUnit `test_*`/`@test`/`#[Test]` + Pest `it`/`test`) in `audit_laravel.py`, per-feature `source_test_cases` mapping in `planner.py`, `_compute_test_translation_coverage` in `parity_report.py`, and unit tests.
- **Priority**: Medium-High
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
  - `engine/migration-planner/planner.py`
  - `engine/reporting/parity_report.py`
  - `tests/test_discovery_and_audit.py`
- **Scope**:
  - Extract individual PHPUnit `public function test_*` / `@test` methods and Pest `it('...')` / `test('...')` test case names across `tests/Feature` and `tests/Unit`.
  - Map discovered source test cases onto `plan.json` feature entries and report Go/Rust native test translation coverage in `parity-report.json` / `parity-report.md`.
- **Acceptance Criteria**:
  - `audit` outputs structured `test_cases` metadata and `parity_report.py` reports test translation coverage without breaking existing summary schemas.

### 24. Shadow Read-Only Replay, Reverse-Rollback Check & Target CI/License Gate
- **Status**: `[x]` Completed - added read-only `shadow_replay` + `--shadow-source-url` CLI in `runner.py`, `crates.io` `license`/`yanked` metadata extraction in `package_advisor.py`, native Go/Rust `deployment/ci/ci.yml` generation in `generator.py`, and unit tests.
- **Priority**: Medium
- **Target Files**:
  - `engine/differential-runner/runner.py`
  - `engine/source-analysis/package_advisor.py`
  - `engine/deployment-generator/generator.py`
  - `tests/test_m4_m6_planner_adapters_and_deployment.py`
- **Scope**:
  - Add read-only `shadow-replay` mode in `runner.py` comparing a live PHP baseline URL directly against a target Go/Rust URL over `GET`/`HEAD` route/log samples (checking status, JSON parity, headers, and latency ratio).
  - Add optional CI workflow generation (`deployment/ci/ci.yml` for Go `go test -race` / Rust `cargo clippy && cargo test`) and `crates.io` license/yanked metadata checks in `package_advisor.py`.
- **Acceptance Criteria**:
  - Shadow-replay diffs live PHP vs target responses directly, `crates.io` license/yanked fields propagate when online/mocked, and CI workflow generation + verification pass unit tests.

---

## Phase 5 — Hardening, Verification Correctness & Real E2E Proof (M7–M11)

### 25. M7 — Verification Correctness (`compare_database.py`, `capture.py`, `runner.py`, `parity_report.py`)
- **Status**: `[x]` Completed — added strict schema diffs (`default`, `indexes`, `check_constraints`, `views`, `triggers`, explicit `unverified_objects`), explicit per-field normalization policies (`exact`, `deterministic`, `format`, `ignored` + reason), evidence-tier classification in `runner.py` & `parity_report.py`, and unit tests.
- **Priority**: Critical
- **Target Files**:
  - `engine/database-comparator/compare_database.py`
  - `engine/behaviour-capture/capture.py`
  - `engine/differential-runner/runner.py`
  - `engine/reporting/parity_report.py`
  - `tests/test_m3_contracts_db_and_replay.py`
- **Scope**:
  - **Strict Schema Fingerprinting**: Upgrade `compare_schemas` to compare column `default` values, `indexes` (names, columns, uniqueness), `check_constraints`, `triggers`, `views`, and `stored_procedures`. Any schema object type not extractable/comparable by the current driver/parser must be explicitly reported under `unverified_objects` and prevent silent `compatible: True` when unsupported DDL objects exist.
  - **Contract-Specific Field Normalization**: Replace blanket default stripping of `id`, `uuid`, `created_at`, `updated_at`, `timestamp`, `token` with explicit per-field normalization policies (`exact`, `deterministic`, `format` regex/ISO, or `ignored` with documented `reason`), warning/failing when unannotated fields differ.
  - **Explicit Evidence Tiers**: Classify contract/report evidence distinctly (`static_discovery`, `source_live_capture`, `target_replay`, `database_delta`, `workflow_verification`) so statically inferred routes never receive `verified` status on compilation alone.
- **Acceptance Criteria**:
  - `compare_schemas` catches default/index/check/trigger/view mismatches and marks unsupported DB objects explicitly `unverified`; `runner.py` enforces per-field normalization policies (`exact` / `format` / `ignored` with reason); `parity_report.py` emits per-feature evidence tiers.

### 26. M8 — Safety & Path Hardening (`safety-guard.py`)
- **Status**: `[x]` Completed — hardened `safety-guard.py` against shell redirects/`sed -i`/`cp`/`tee`/inline-script writes, symlink escapes, and production DB mutations, with bypass tests in `test_framework_intelligence_and_state.py`.
- **Priority**: Critical
- **Target Files**:
  - `hooks/scripts/safety-guard.py`
  - `tests/test_framework_intelligence_and_state.py`
- **Scope**:
  - **Shell Write & Redirect Detection**: Detect bash/run_command mutations (`>`, `>>`, `tee`, `sed -i`, `cp`, `mv`, `rm`, `touch`, `install`, `chmod`, `python3 -c` file writes) targeting the read-only PHP source directory or unapproved Go/Rust target directories.
  - **Symlink Resolution**: Resolve all path arguments (`Path.resolve()`) and shell targets so symlink traversal cannot bypass `_is_within`.
  - **Isolated DB Connection Profile Check**: Flag non-isolated / production-looking DB commands or env targets during verification runs unless explicitly scoped to isolated test DBs.
  - **Bypass Tests**: Add adversarial hook-bypass unit tests (symlinks, `sed -i`, shell redirects, `cp` into PHP source, target bash write before `approve-plan`).
- **Acceptance Criteria**:
  - Adversarial bash/symlink bypass attempts targeting PHP source or unapproved target directories are reliably blocked by `safety-guard.py`.

### 27. M9 — Target-Aware Deployment & Framework Evidence (`generator.py`, `state_manager.py`, `skills/migrate/SKILL.md`)
- **Status**: `[x]` Completed — derived Go/Rust toolchain versions (`go.mod`, `Cargo.toml`/`rust-toolchain.toml`), Vite frontend & runtime asset stages in `Dockerfile`, switched Compose runtime `env_file` to `.env`, scanned target subcommands (`queue:work`, `schedule:run`), and added `record-framework-evidence` in `state_manager.py`.
- **Priority**: High
- **Target Files**:
  - `engine/deployment-generator/generator.py`
  - `engine/checkpoint-manager/state_manager.py`
  - `skills/migrate/SKILL.md`
  - `tests/test_m4_m6_planner_adapters_and_deployment.py`
- **Scope**:
  - **Toolchain & Target-Aware Dockerfiles**: Extract actual Go version from target `go.mod` and Rust toolchain version/MSRV from `Cargo.toml`/`rust-toolchain.toml` instead of hardcoding `golang:1.26-bookworm` / `rust:1.85-bookworm`. Include Node/Vite asset build stages when `frontend_stack.uses_vite` is true, and copy full needed Rust runtime assets (`resources/`, `database/` if present).
  - **Compose & Command Verification**: Stop referencing `production.env.example` directly in Compose (`env_file: .env` with explicit setup note) and verify `queue:work` / `schedule:run` handlers exist in target Go/Rust sources (reporting missing entrypoints in `verify_deployment`). Add optional `docker build` dry-run/smoke check when `docker` is requested.
  - **Framework Instruction Audit Trail**: Add `record_framework_evidence` in `state_manager.py` persisting per-feature `{feature, framework, framework_version, loaded_instructions, documentation_references, implementation_reviewed}` in `.laravel-migrate/state.json`.
- **Acceptance Criteria**:
  - Deployment configs derive exact versions & asset stages from real target files and verify worker/scheduler subcommands; `state_manager.py` enforces/records loaded skill evidence cleanly.

### 28. M10 — Honest Documentation & Workspace Scope Positioning (`README.md`)
- **Status**: `[x]` Completed — replaced over-broad marketing language in `README.md` with accurate toolkit positioning, documented workspace discovery depth (`audit/SKILL.md` & `README.md`), explicit verification evidence tiers, and updated safety guard details.
- **Priority**: Medium-High
- **Target Files**:
  - `README.md`
  - `skills/{audit,plan,verify}/SKILL.md`
- **Scope**:
  - Replace over-broad marketing claims (e.g., *"with zero production data loss"*, unconditional *"Production-Hardened Coverage"*) with accurate engineering claims distinguishing deterministic verification checks from areas requiring live staging replay/developer review.
  - Explicitly document workspace discovery depth (workspace root + immediate child directories only) and strict evidence tiers (`static_discovery` vs live `target_replay` + `database_delta`).
- **Acceptance Criteria**:
  - `README.md` accurately states scope, evidence guarantees, and workspace layout boundaries without unsubstantiated claims.

### 29. M11 — Real `laravel new` End-to-End Integration Proof
- **Status**: `[x]` Completed — added `tests/test_e2e_real_laravel_migration.py` executing full end-to-end migration pipeline against live PHP (`php -S`), compiled Go (`go build`), compiled Rust (`rustc`), and isolated SQLite DBs with schema + row-delta + applied-migrations + deployment + parity report verification (skipping cleanly when toolchains are absent).
- **Priority**: High
- **Target Files**:
  - `tests/test_e2e_real_laravel_migration.py` (new)
- **Scope**:
  - Create a representative PHP Laravel fixture app (auth, relational schema + migrations, HTTP CRUD, transactional write, queued job, seeded data) backed by SQLite, and execute the full toolkit pipeline against real `laravel new --go` and `laravel new --rust` scaffolds (or real compiled Go/Rust sample servers when `laravel` CLI / `go` / `cargo` are available on the machine) verifying actual build, live HTTP replay, and isolated SQLite database delta parity.
  - Ensure unit tests skip gracefully with an explicit skip reason when external binaries (`laravel`, `go`, `cargo`) are absent (e.g., minimal CI containers), while running full live E2E when toolchains are installed locally!
- **Acceptance Criteria**:
  - Full E2E test builds & runs live PHP-contract + DB-delta verification against official Go/Rust scaffolds when `laravel`/`go`/`cargo` exist on PATH, and reports clearly without false-positives.

---

## Phase 6 — Critical Verification Correctness, Catalog Introspection, Compatibility Ledger & Framework E2E Proof (M12–M17)

### 30. M12 — Critical Comparator & Runner Correctness Hotfixes
- **Status**: `[x]` Completed — included `extra_tables` (with `--allow-extra-table`), `extra_in_target_db`, and per-migration `batch` equality in `compare_database.py`; parsed real `ON DELETE` / `ON UPDATE` FK actions in DDL; enforced missing `Content-Type` header and download `byte_length` checks in `runner.py`.
- **Priority**: Critical
- **Target Files**:
  - `engine/database-comparator/compare_database.py`
  - `engine/differential-runner/runner.py`
  - `tests/test_m3_contracts_db_and_replay.py`
- **Scope**:
  - Include `extra_tables` in `compare_schemas()` failure detection (with optional explicit `allowed_extra_tables` policy override rather than silent acceptance).
  - Include `extra_in_target_db` and per-migration `batch` assignment equality in `compare_applied_migrations()`.
  - Parse real `ON DELETE <action>` and `ON UPDATE <action>` foreign-key clauses in `parse_sql_ddl_schema()` instead of hardcoding `NO ACTION`.
  - Fail when `content_type_prefix` is expected in `evaluate_response()` and the response omits `Content-Type`; enforce exact/mismatch checks on `expected_download.byte_length` instead of only rejecting `0` bytes.
- **Acceptance Criteria**:
  - Extra tables, unexpected `migrations` rows, batch mismatches, FK action diffs, omitted `Content-Type`, and mismatched download byte lengths all fail verification in unit tests.

### 31. M13 — Native DB Catalog Introspection & Consistent Snapshots
- **Status**: `[x]` Completed — upgraded SQLite snapshots to `PRAGMA table_xinfo` (virtual/generated columns + virtual table tracking), added `parse_postgres_catalog` / `parse_mysql_catalog`, and wrapped PostgreSQL & MySQL row exports in repeatable-read transactions with JSON row encoding.
- **Priority**: Critical
- **Target Files**:
  - `engine/database-comparator/compare_database.py`
  - `tests/test_m3_contracts_db_and_replay.py`
- **Scope**:
  - Upgrade SQLite snapshot to inspect `pragma_table_xinfo`, virtual/generated columns (`hidden`), `sqlite_master` (`view`, `trigger`), and index column metadata cleanly.
  - Upgrade `snapshot_postgres()` and `snapshot_mysql()` to inspect live catalog metadata (`pg_catalog`/`information_schema` tables, column defaults, `update_rule`/`delete_rule` FKs, indexes/uniqueness, check constraints, views, triggers, procedures/extensions) and dump rows transactionally (`--single-transaction` for `mysqldump` / consistent snapshot options / JSON-safe MySQL row encoding without `\t`/`\n` splitting corruption).
- **Acceptance Criteria**:
  - Live Postgres/MySQL catalog helpers and SQLite `table_xinfo` inspection parse/compare defaults, FK actions, views, triggers, and generated/unsupported objects accurately under unit tests.

### 32. M14 — Fail-Closed Safety Guard, Complete Fingerprinting & Recursive Route Audit
- **Status**: `[x]` Completed — made `safety-guard.py` fail closed on malformed hook JSON & corrupt `state.json`, expanded mutator patterns (`perl -pi`, `find -exec`, `xargs`, `dd`, `git apply`, `awk`), expanded `FINGERPRINT_PATTERNS` (`resources/`, `public/`, `bootstrap/`, `lang/`, `tests/`, lockfiles), and added recursive `routes/**/*.php` + bootstrap custom route file discovery in `audit_laravel.py`.
- **Priority**: High
- **Target Files**:
  - `hooks/scripts/safety-guard.py`
  - `engine/checkpoint-manager/state_manager.py`
  - `engine/source-analysis/audit_laravel.py`
  - `tests/test_framework_intelligence_and_state.py`
  - `tests/test_discovery_and_audit.py`
- **Scope**:
  - Make `safety-guard.py` fail closed (`deny` / exit `2`) on malformed hook JSON and unreadable/corrupt `.laravel-migrate/state.json`, and expand mutator detection (`perl -pi`, `find -exec`, `xargs`, `dd`, `git apply`, `awk`).
  - Expand `FINGERPRINT_PATTERNS` in `state_manager.py` to include `resources/**/*`, `public/**/*`, `bootstrap/**/*.php`, `lang/**/*`, `tests/**/*.php`, `package.json`, and `.env.example`.
  - Expand `inspect_routes_static` in `audit_laravel.py` to scan `routes/**/*.php` recursively and detect custom route registrations in `bootstrap/app.php` / `app/Providers/RouteServiceProvider.php`.
- **Acceptance Criteria**:
  - Malformed hook payloads and additional shell mutators are denied; changes to `resources/`, `bootstrap/`, `lang/`, or nested `routes/api/v1.php` trigger source drift and route inventory updates cleanly.

### 33. M15 — Semantic Laravel Parity Checks & Target-Aware CI/Deployment Gates
- **Status**: `[x]` Completed — added `allowed_statuses`, `middleware_order`, localized `validation_error_messages`, and `sorted_by` checks in `runner.py`; derived Go versions & lockfile-aware JS package manager commands + CGO flags in `generator.py`, added frontend CI stages, and enforced missing health/queue/schedule entrypoint failures in `verify_deployment`.
- **Priority**: High
- **Target Files**:
  - `engine/differential-runner/runner.py`
  - `engine/deployment-generator/generator.py`
  - `tests/test_m3_contracts_db_and_replay.py`
  - `tests/test_m4_m6_planner_adapters_and_deployment.py`
- **Scope**:
  - Support semantic parity assertions in `runner.py` for auth guard status enforcement (`401`/`403` vs `200`/`302`), middleware-order markers, pagination/sort stability checks, and validation message/locale parity.
  - Remove hardcoded `go-version: '1.26'` and unconditional `npm ci` / `CGO_ENABLED=0` in `generator.py`: derive Go version from `go.mod`, handle `package-lock.json` / `pnpm-lock.yaml` / `yarn.lock` / `bun.lock` cleanly in Dockerfile & CI, include frontend asset build stages in CI when `uses_vite`, and fail `verify_deployment()` when target health routes or detected `queue:work`/`schedule:run` subcommands are missing.
- **Acceptance Criteria**:
  - Deployment templates adapt dynamically to target Go/Rust toolchains + package managers, and `verify_deployment` fails when required worker/scheduler/health entrypoints are absent.

### 34. M16 — Migration Compatibility Ledger (`parity_report.py`, `state_manager.py`)
- **Status**: `[x]` Completed — implemented `build_compatibility_ledger()` emitting `.laravel-migrate/reports/compatibility-ledger.json` and embedding ledger summaries into `parity-report.{json,md}`.
- **Priority**: High
- **Target Files**:
  - `engine/reporting/parity_report.py`
  - `tests/test_m4_m6_planner_adapters_and_deployment.py`
- **Scope**:
  - Generate `.laravel-migrate/reports/compatibility-ledger.json` (and embed summary in `parity-report.{json,md}`) mapping every discovered PHP route, table/constraint, command/schedule, queue job, source test, contract, target artifact, verification `evidence_tier`, status, and explicit blocker note.
- **Acceptance Criteria**:
  - `parity_report.py` emits deterministic Compatibility Ledger rows tying audit inventory, plan features, database tables, contracts, and target verification evidence without orphan claims.

### 35. M17 — Genuine `laravel new --go` & `laravel new --rust` Framework Integration Tests
- **Status**: `[x]` Completed — added `TestScaffoldedLaravelFrameworkE2E` running end-to-end discovery, framework intelligence, Go build/vet/fmt/JS checks, Rust security/independence checks, deployment checks, and Compatibility Ledger generation against live `laravel new --go` and `laravel new --rust` scaffolds.
- **Priority**: High
- **Target Files**:
  - `tests/test_e2e_real_laravel_migration.py`
- **Scope**:
  - Separate minimal PHP/Go/Rust protocol harness tests from real scaffolded `laravel new --go` and `laravel new --rust` integration tests (running whenever `laravel`, `go`, `cargo`, `php` exist on PATH, cleanly skipped with reason otherwise) verifying real `AGENTS.md`/`.agents/skills/` discovery, native compilation (`go build`/`cargo check`), native tests, HTTP replay, SQLite parity, and Compatibility Ledger output.
- **Acceptance Criteria**:
  - Real `laravel new --go` / `--rust` integration tests pass end-to-end locally with installed toolchains and skip transparently on minimal CI runners.

---

## Phase 7 — Verification Truthfulness, Comparator Completeness & Real Migration Proof (M18–M23)

> **Core Invariant**: If the toolkit cannot prove that a behaviour, schema property, or operational requirement is preserved, it must report that uncertainty explicitly (`unverified` / `partially_verified` / `blocked`) and never convert missing or partial evidence into `verified`.

### 36. M18 — P0: Verification Truthfulness (`parity_report.py`, `generator.py`)
- **Status**: `[x]` Completed — required all required route/feature contracts with concrete non-empty `evidence_tier` to pass before `verified`, enforced all 8 mandatory gates (`native_gates`, `security_scan`, `differential_contracts`, `database_parity`, `migration_history`, `applied_migrations`, `deployment_readiness`, `source_drift`), separated `static_ready` from `runtime_verified`, aligned Compose DB credentials & healthchecks with `production.env.example`, and removed CI CWD path check.
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/reporting/parity_report.py`
  - `engine/deployment-generator/generator.py`
  - `tests/test_m4_m6_planner_adapters_and_deployment.py`
- **Scope**:
  - Require ALL matched contracts for a route and feature to be `"verified"` (`statuses == {"verified"}`) with non-empty explicit `evidence_tier != "static_discovery"` (missing `evidence_tier` defaults to `"unverified"`, never `"target_replay"`). Track `required` vs `optional` contracts and surface `source_live_capture` alongside `target_replay`.
  - Include all mandatory gates (`native_gates`, `security_scan`, `differential_contracts`, `database_parity`, `migration_history`, `applied_migrations`, `deployment_readiness`, `source_drift`) in `parity_report.py`'s `overall_status` decision so any missing/unverified mandatory gate prevents `overall_status = "verified"`.
  - Expose `static_ready` explicitly in `generator.py` (`verify_deployment()` keeping `ready` cleanly scoped or separate runtime flags `runtime_verified`), fix the `Path("package-lock.json")` CWD bug in `_render_ci_workflow()`, and sync Compose DB credentials + host/port/healthchecks/volumes with `production.env.example`.
- **Acceptance Criteria**:
  - Partial/mixed route contracts stay `partially_verified`, missing evidence stays `unverified`, missing security/migration/drift gates block `overall_status = "verified"`, and CI workflow rendering uses target lockfile metadata.

### 37. M19 — P0: Database Comparator Completeness (`compare_database.py`)
- **Status**: `[x]` Completed — added explicit `catalog_inspection` degradation tracking (`status`, `method`, `schemas_inspected`, `inspection_errors`), grouped composite FKs & indexes, parsed partial `WHERE` & expression indexes, expanded SQLite/Postgres/MySQL catalog introspection & sequences, added binary-safe BLOB encoding, and switched PK-less row deltas to multiset comparison.
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/database-comparator/compare_database.py`
  - `tests/test_m3_contracts_db_and_replay.py`
- **Scope**:
  - Record explicit `catalog_inspection` metadata (`status`, `method`, `schemas_inspected`, `inspection_errors`, `unsupported_objects`) across SQLite, PostgreSQL, and MySQL snapshots; never silently convert failed/fallback catalog queries into `"verified"`.
  - Group composite multi-column FKs (with constraint name, ordered columns, referenced schema/table/columns, `on_update`, `on_delete`), group composite indexes cleanly, preserve partial-index `WHERE` predicates and expression index definitions cleanly, and mark unsupported index/constraint features `unverified`.
  - Complete live MySQL `information_schema` catalog inspection (`COLUMNS`, `REFERENTIAL_CONSTRAINTS` + `KEY_COLUMN_USAGE`, `STATISTICS`, `TABLE_CONSTRAINTS`/`CHECK_CONSTRAINTS`, `VIEWS`, `TRIGGERS`, `ROUTINES`) and multi-schema PostgreSQL discovery (plus sequence values / SQLite `sqlite_sequence`).
  - Wrap SQLite snapshots inside an explicit read transaction, encode BLOBs safely (`__blob_base64__` / `__blob_sha256__`), and compare PK-less table deltas via multiset canonical row counts rather than positional `__row_{idx}` keys.
- **Acceptance Criteria**:
  - Composite FK differences, partial index predicate diffs, expression index diffs, sequence drift, SQLite BLOBs, PK-less multiset row diffs, malformed MySQL JSON, and Postgres catalog access failures are all caught accurately in unit tests.

### 38. M20 — P0: PHP-to-`laravel new --go` & `--rust` Scaffold + Synthetic Pipeline E2E (`test_e2e_real_laravel_migration.py`)
- **Status**: `[x]` Implemented (synthetic pipeline & scaffold handler tests) — validates `TestRealCompiledE2EMigration` (`net/http` Go / Rust binary + SQLite) and `TestRealFrameworkMigrationE2E` (`laravel new --go` / `--rust` scaffold with test-authored handler + `go test`/`cargo test` + SQLite parity); full Composer-installed Laravel app workflow generation & execution tracked in M31/M36.
- **Priority**: P0 (Critical)
- **Target Files**:
  - `tests/test_e2e_real_laravel_migration.py`
- **Scope**:
  - Keep scaffold validation cleanly named (`TestScaffoldedLaravelFrameworkE2E`) while adding **real migration E2E proof** (`TestRealFrameworkMigrationE2E`): create an actual Laravel PHP source fixture (routes, SQLite schema + migrations, transactional write, JSON endpoint), migrate its handlers/SQLite schema cleanly inside genuine `laravel new --go` and `laravel new --rust` scaffolds, run real `go test` / `cargo test` without waiving Postgres failures, execute differential HTTP capture + replay + schema/delta/applied-migration verification + security scan + deployment + Compatibility Ledger, and assert honest `verified` parity end-to-end.
- **Acceptance Criteria**:
  - Genuine `laravel new --go` / `--rust` migration E2E executes full PHP -> target HTTP + SQLite DB parity when `php`, `laravel`, `go`, `cargo` are available.

### 39. M21 — P1: Runtime Deployment & Container Execution Verification
- **Status**: `[x]` Completed — added `verify_deployment_runtime()` (`--verify-runtime`, `--binary`, `--health-url`, `--docker-build`) executing live HTTP `/up`, DB check, worker, scheduler, Docker build, and SIGTERM graceful-shutdown checks cleanly alongside `static_ready`.
- **Priority**: P1 (High)
- **Target Files**:
  - `engine/deployment-generator/generator.py`
  - `tests/test_m4_m6_planner_adapters_and_deployment.py`
- **Scope**:
  - Separate `static_ready`, `image_build_verified`, `container_start_verified`, `health_verified`, `database_connectivity_verified`, `worker_verified`, and `scheduler_verified` checks so `docker build` + live container startup/health/worker/scheduler runs upgrade runtime readiness honestly when Docker is exercised.

### 40. M22 — P1: Live Runtime Laravel Discovery & Source Reconciliation
- **Status**: `[x]` Completed — added `inspect_runtime_artisan()` (`route:list`, `about`, `schedule:list`, `event:list`, `composer show --locked`) and `reconcile_source_and_runtime()` tagging `discovered_from_source`, `registered_at_runtime`, `observed_in_execution`, and `not_resolved`.
- **Priority**: P1 (High)
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
  - `tests/test_discovery_and_audit.py`
- **Scope**:
  - Expand optional read-only `--run-artisan` discovery to capture `php artisan about --json`, `php artisan schedule:list --json`, `php artisan event:list --json`, and `composer show --locked --format=json`, tagging items as `discovered_from_source`, `registered_at_runtime`, `observed_in_execution`, or `not_resolved`.

### 41. M23 — P1: Production Data-At-Rest, Session/Queue Continuity & Integration Sandboxing
- **Status**: `[x]` Completed — added `inspect_external_integrations()` (payment/email/SMS/OAuth/storage/search with sandbox/timeout/idempotency hints), circular feature dependency cycle detection (`dependency_cycles`) in `planner.py`, and cross-runtime `Crypt`/Sanctum/`$2y$`/`$argon2id$` probes in `runner.py`.
- **Priority**: P1 (High)
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
  - `engine/migration-planner/planner.py`
  - `engine/differential-runner/runner.py`
- **Scope**:
  - Add cross-runtime interoperability probes (Laravel `Crypt` payload format, `$2y$`/`$argon2id$` & Sanctum SHA-256 token verification, PHP `serialize()` job/session drain checks, external payment/webhook/email/SMS sandbox inventory, and worker idempotency/shutdown checks).

---

## Phase 8 — Runtime Gate Integrity, `.dockerignore`, Multi-Toolchain CI & Framework E2E Proof (M24–M30)

### 42. M24 — P0: Runtime Verification Correctness, `.dockerignore` & Multi-Job CI
- **Status**: `[x]` Completed — replaced aggregate probe boolean with explicit per-check statuses (`passed`, `failed`, `not_run`, `not_applicable`) across all 8 runtime gates in `generator.py`, required clean exit `0` + post-shutdown port close for `graceful_shutdown_verified`, generated & enforced `.dockerignore`, made Compose `redis`/`worker` conditional, added `--worker-cmd`/`--scheduler-cmd`/`--db-check-cmd`/`--business-url` CLI args + timeouts + URL checks, sanitized Artisan runtime env + tracked per-command status in `audit_laravel.py`, added `dependency_cycle_resolutions` in `planner.py`, added `tested_coverage` in `runner.py`, and split `.github/workflows/ci.yml` into `python-engine`, `go-framework`, and `rust-framework` jobs.
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/deployment-generator/generator.py`
  - `engine/source-analysis/audit_laravel.py`
  - `engine/migration-planner/planner.py`
  - `engine/differential-runner/runner.py`
  - `.github/workflows/ci.yml`
  - `tests/test_m4_m6_planner_adapters_and_deployment.py`
- **Scope**:
  - Make `verify_deployment_runtime()` track individual statuses (`passed`, `failed`, `not_run`, `not_applicable` derived from inventory) across all 8 runtime checks (`image_build_verified`, `container_start_verified`, `health_endpoint_verified`, `business_endpoint_verified`, `database_connectivity_verified`, `worker_execution_verified`, `scheduler_execution_verified`, `graceful_shutdown_verified`).
  - Require `--verify-runtime` to fail when zero runtime probes or any applicable check is `not_run`/`failed`; reject unhandled `-15` signals on shutdown (require clean exit `0` + post-shutdown connection rejection); add explicit `timeout=` on all subprocess probes; validate/restrict `--health-url` schemes/destinations safely; expose `--business-url`, `--worker-cmd`, `--scheduler-cmd`, `--db-check-cmd` via CLI; clean up test image tags cleanly.
  - Generate and verify target `.dockerignore` excluding `.env*` (except safe examples), `.git`, `.laravel-migrate`, `*.sqlite*`, `*.key`, `*.pem`, logs, and node/vendor caches; emit `redis` in Compose only when queue/cache/broadcast usage exists.
  - Add per-command status (`completed`/`partial`/`failed`/`not_run`) + disposable-env sanitization (`APP_ENV=testing`, `DB_CONNECTION=sqlite`) on `inspect_runtime_artisan()`, actionable `dependency_cycle_resolutions` in `planner.py`, and route coverage metrics (`tested_coverage`) in `runner.py`.
  - Split `.github/workflows/ci.yml` into explicit `python-engine`, `go-framework`, and `rust-framework` jobs with Node 24-safe actions.

### 43. M25 — P0: Scaffolded Framework Pipeline & Synthetic E2E Separation
- **Status**: `[x]` Implemented (scaffold & synthetic parity) — separates `TestSyntheticMigrationPipelineE2E` (`synthetic_migration_pipeline_e2e`) from `TestRealFrameworkMigrationE2E` (`audit` -> `plan` -> `approve-plan`, `laravel new --go`/`--rust` handler tests & binaries, differential replay with `tested_coverage`, SQLite parity, `.dockerignore`/deployment verification, and strict Compatibility Ledger without waived failures); runnable Composer-installed multi-app corpus execution tracked in M31/M36.
- **Priority**: P0 (Critical)
- **Target Files**:
  - `tests/test_e2e_real_laravel_migration.py`
- **Scope**:
  - Clearly separate synthetic pipeline wiring (`TestSyntheticMigrationPipelineE2E` -> `synthetic_migration_pipeline_e2e`) from genuine Go & Rust framework E2E tests (`test_e2e_migrate_php_app_into_genuine_laravel_go_scaffold` and `test_e2e_migrate_php_app_into_genuine_laravel_rust_scaffold`), executing `audit` -> `plan` -> `approve-plan` -> framework handler/migration implementation -> native `go test` / `cargo check` + `cargo test` -> live binary HTTP replay + SQLite parity + runtime deployment probe + strict `verified` Compatibility Ledger.

### 44. M26–M30 — Engine Parity Hardening & Synthetic 6-Archetype Audit/Planning Corpus
- **Status**: `[x]` Implemented (engine probes + audit/planning corpus) — verified across helper probes, sequence checks, cutover rehearsal, and synthetic 6-archetype audit/planning/DDL fixtures (`tests/test_corpus_compatibility.py`); full runnable Composer-installed PHP/target execution moved to **M31–M36**.
- **Priority**: P1–P2
- **Implemented Scope**:
  - **M26**: Laravel `Crypt` AES-CBC & AES-GCM envelope validation with `APP_PREVIOUS_KEYS` key rotation (`verify_laravel_crypt_envelope`), HMAC signed URL verification + expiration check (`verify_laravel_signed_url`), and PHP `serialize()` session/queue payload classifier (`inspect_php_serialized_payload`).
  - **M27**: Auto-increment / PostgreSQL sequence continuity comparison (`check_sequence_continuity` rejecting target sequences behind source), strict `DEFAULT_VOLATILE_COLS = ()` (failing by default on `created_at`/`updated_at` diffs), and explicit `column_policies` (`exact`, `tolerance`, `deterministic`, `ignored` with mandatory `reason`).
  - **M28**: Cross-tenant negative HTTP isolation probe (`run_cross_tenant_negative_probe` requiring 401/403/404 and zero cross-tenant markers) and persistent-worker memory/FD/leak soak probe (`run_worker_soak_probe`).
  - **M29**: Expand-contract cutover & rollback rehearsal verifier (`verify_cutover_rehearsal` enforcing queue draining or queue-bridge coexistence, sequence continuity, and verified backups).
  - **M30**: Synthetic compatibility corpus of 6 reference Laravel archetypes (`laravel-api-shop`, `laravel-saas`, `laravel-admin`, `laravel-heavy-queue`, `laravel-integration`, `laravel-legacy`) defined in `tests/fixtures/corpus/corpus.json` and validated across audit extraction, `state_compatibility` classification, migration planning, DDL schema generation, and parity gating.

---

## Phase 9 — State Compatibility Enforcement & Production E2E Verification (M31–M42)

### 45. M31 — P0: Real Composer-Installed Laravel Package Interoperability
- **Status**: `[x]` Implemented (`tests/test_live_php_interop.py` & `tests/test_m39_sanctum_session_and_queue_e2e.py`) — Boots real `composer create-project laravel/laravel` applications verifying `Encrypter`/`previousKeys()`, `UrlGenerator::temporarySignedRoute`, `Hash::make()`, Sanctum bearer token lifecycle (`verify_sanctum_token_lifecycle()`, `generate_sanctum_middleware()`), DB-backed PHP session handoff (`parse_php_serialized_value()`, `inspect_laravel_session_row()`), and real `ShouldQueue` `php artisan queue:work` payload inspection/drain (`inspect_laravel_queue_job_payload()`).
- **Priority**: P0

### 46. M32 — P0: Real PostgreSQL Migration Parity & Single-Transaction Catalog Snapshots
- **Status**: `[x]` Implemented (`tests/test_live_postgres_and_docker_runtime.py` & `tests/test_m38_real_laravel_postgres_migration.py`) — `generate_postgres_ddl_from_effective_schema()` separates table creation from deferred `ALTER TABLE` foreign keys, `snapshot_postgres()` runs `POSTGRES_CATALOG_SQL` and `row_to_json` inside a single `REPEATABLE READ READ ONLY` transaction, and `tests/test_m38_real_laravel_postgres_migration.py` executes real Composer `php artisan migrate --force` -> `scaffold_target` Go (`go build`) & Rust targets hitting live PostgreSQL 16.
- **Priority**: P0

### 47. M33 — P1: Runtime Binary vs Container Separation & Real Docker Lifecycle Verification
- **Status**: `[x]` Implemented (`tests/test_live_postgres_and_docker_runtime.py` & `tests/test_m40_compose_stack_and_non_root.py`) — `verify_deployment_runtime()` strictly distinguishes `binary_start_verified`, `container_start_verified`, and `compose_stack_start_verified`, builds images, verifies `USER nonroot:nonroot` / UID `10001` non-root execution, inspects `docker save` image tar bytes for zero secret leakage, and tests live multi-service Docker Compose lifecycles (`app`, `worker`, `scheduler`, `redis`, `db`) plus graceful teardown.
- **Priority**: P1

### 48. M34 — P1: Protected Column Normalization & Mandatory State Compatibility Planning
- **Status**: `[x]` Implemented (`tests/test_live_postgres_and_docker_runtime.py` & `tests/test_m41_dual_traffic_coexistence_and_rollback.py`) — `compare_deltas()` blocks unapproved `ignored`/`deterministic` normalization on protected columns (`id`, FK, tenant/owner, financial/monetary, security/auth), requires explicit pattern/transform presets for `deterministic` and finite non-negative `max_delta` for `tolerance`, and `verify_coexistence_and_rollback()` proves live PHP/Go/Rust dual-traffic coexistence on shared PostgreSQL/Redis with post-write rollback verification.
- **Priority**: P1

### 49. M35 — P1: Laravel Semantic Regression Suite
- **Status**: `[x]` Implemented (`tests/test_m50_and_m35_orchestration_and_semantics.py` & `tests/test_m45_m46_m47_db_eloquent_and_tenant_semantics.py`) — Live semantic regression tests against Composer `laravel/laravel` (HTTP middleware, validation, Gates/Policy/events, container/kernel routes), PostgreSQL 16 (Eloquent scopes/casts/morphs/pivots/soft-deletes, transactions/savepoints/`afterCommit`/row locks), and Redis 7 (`SET PX NX` distributed lock + atomic release semantics).
- **Priority**: P1

### 50. M36 / M42 — P2: Runnable 6-Archetype Compatibility Corpus Execution
- **Status**: `[x]` Implemented (`tests/test_m42_m48_m49_corpus_frontend_and_ops.py`) — Audits, plans, generates Go & Rust code (`scaffold_target`) and deployments across all 6 corpus archetypes (`laravel-api-shop`, `laravel-saas`, `laravel-admin`, `laravel-heavy-queue`, `laravel-integration`, `laravel-legacy`), compiles all 6 `laravel new --go` targets via `go build ./...`, and verifies cross-target parity ledger outputs.
- **Priority**: P2

### 51. M37 — P0: Enforced State Compatibility Gate (Audit -> Plan -> Verify -> Parity)
- **Status**: `[x]` Implemented & Gate-Enforced — `classify_state_boundaries()` resolves drivers from `.env` + `config/*.php` defaults and emits `detected`, `strategy_selected`, `approval_required`, `implementation_status`, `verification_status`, and `rollback_verified`; `planner.py` consumes `inventory["state_compatibility"]` into `plan.json` / `migration-plan.md` (`state_compatibility` feature + `state_approvals_required`); `state_manager.py verify-state` records `.laravel-migrate/verification/state-compatibility.json`; `parity_report.py` enforces `state_compatibility` as a **mandatory 9th gate** blocking `overall_status = "verified"` when any boundary is unverified, unapproved, failed, or lacks rollback verification.
- **Priority**: P0

### 52. M37.1 — P0: State Verification Anti-Self-Certification & Config Provenance Hardening
- **Status**: `[x]` Implemented — Removed `"verified"`/`True` defaults in `state_manager.py` `record_state_verification()`; required structured `evidence_artifact` & `rollback_artifact` JSON files with live SHA-256 verification and `exit_code == 0`; rejected unknown boundary IDs and unapproved strategy deviations from `plan.json`; bound state records to `audit_sha256` & `source_fingerprint_sha256`; removed missing-audit fallback certification in `parity_report.py`; added nested `env()` resolution with 5 provenance tiers (`effective_config_confirmed`..`not_resolved`) in `audit_laravel.py`; expanded `FINGERPRINT_PATTERNS`; and replaced blind E2E boundary stamping with artifact-backed DB parity + cutover rehearsal verification.
- **Priority**: P0

### 53. M37.2 — P0: Protected Normalization Policies, MySQL Snapshot Honesty & Runtime Isolation
- **Status**: `[x]` Implemented — Blocked `"tolerance"` normalization on protected columns by default (`id`, PKs, FKs, tenant, financial, security), switched tolerance math to `decimal.Decimal`, enforced bounded `re.fullmatch` + 1-to-1 bijective mapping on `"deterministic"`, recorded `suppressed_mismatches_count` and `suppressed_sample_diffs`, marked MySQL snapshots explicitly as `single_transaction_snapshot: False` with explicit JSON row parse errors, separated `compose_config_verified` & `compose_services_verified` from `compose_stack_start_verified`, and upgraded live Docker verification tests to decompress `docker save` layers via `tarfile` and probe in-flight `/slow` request completion across `SIGTERM`.
- **Priority**: P0

### 54. M37.3 — P0: Evidence Provenance, Path Containment & Boundary Binding
- **Status**: `[x]` Implemented — Restricted all verification & rollback artifacts strictly inside `.laravel-migrate/verification/` (rejecting path traversal, outside files, and symlinks via `_resolve_verification_artifact`); replaced generic truthy signal matching with strict `schema_version=1` producer/assertion validation (`APPROVED_EVIDENCE_PRODUCERS`, `BOUNDARY_REQUIRED_CHECKS`, active `target`, `audit_fingerprint`, `source_fingerprint`, `plan_fingerprint`, non-zero exit rejection, and dedicated `database-parity.json` / `cutover-rehearsal.json` schemas scoped strictly to `state.database_records`); added `execute_state_probe()` (`run-state-probe`) and external CI importer `import_state_evidence()` (`import-evidence`); and fixed `--command` argparse `dest` collision on `verify-state`.
- **Priority**: P0

### 55. M37.4 — P0: Strict Strategy-Aware Rollback & Recovery Contracts
- **Status**: `[x]` Implemented — Defined `ROLLBACK_CONTRACTS` across all strategies (`preserve`, `transform`, `bridge`, `drain`, `invalidate_with_approval`). Reversible strategies require verified passing `rollback_artifact`; irreversible strategies (`drain`, `invalidate_with_approval`) require either a passing rollback artifact or explicit `recovery_limitation_acknowledged=True`, `approved=True`, `approved_by`, and `recovery_limitation_reason` (failing closed in `parity_report.py` as `blocked` otherwise).
- **Priority**: P0

### 56. M37.5 — P1: PHP Config Expression Parser, DB Policy Hardening, Feature Dependencies & Strict Go/Rust Gates
- **Status**: `[x]` Implemented — Replaced the regex driver extractor in `audit_laravel.py` with a PHP config tokenizer and recursive-descent expression evaluator (`_tokenize_php_config`, `_eval_php_expr`, `_extract_php_config_driver`) resolving nested `env()` calls, `config()` fallbacks, `??`, ternary expressions, comments, and array-depth scoping cleanly, plus explicit `dict[str, Any]` inventory typing. Hardened `compare_database.py` with semantic/unique-index protected column classification, currency/unit mismatch blocks on numeric `tolerance`, structured `approval_record` validation (`column`, `expires_at`, `currency`/`unit`, `max_affected_rows`), and explicit `mapping_manifest` / `transform_fn` verification on `deterministic` mappings. Added `depends_on`, `required_database_objects`, `required_state_boundaries`, and `required_framework_capabilities` in `planner.py` enforced by `build_compatibility_ledger()`, and upgraded native gates in `adapter.py` to `go test -race ./...`, `cargo clippy --all-targets --all-features -- -D warnings`, and `cargo test --all-targets`.
- **Priority**: P1

### 57. M37.6 — P0: Independent Assertion Parsing, Provenance Preservation, Complete Check Subset & Probe Safety
- **Status**: `[x]` Implemented — Removed caller-trusted `--assertions-total` and DB/cutover shortcut bypasses in `state_manager.py`; `execute_state_probe()` now parses actual test framework output (`unittest`, `pytest`, `go test -json`, `cargo test`, `phpunit`, or structured `LARAVEL_MIGRATE_PROBE_RESULT`), marks commands emitting zero test assertions as `unverified`, enforces bounded timeouts + `os.killpg` process-group termination + 256 KB output caps + scrubbed env + destructive-command blocks, and emits schema-v1 artifacts via `compare_database.py build_database_parity_artifact()` and `generator.py verify_cutover_rehearsal(workspace=...)`. `import_state_evidence()` preserves original producers/fingerprints and rejects stale revisions lacking matching `audit_fingerprint` / `source_fingerprint` / `plan_fingerprint` or CI `workflow_run_id`/`commit_sha`. Enforced `.issubset()` across `BOUNDARY_REQUIRED_CHECKS` so partial check arrays fail.
- **Priority**: P0

### 58. M37.7 — P0: Complete Dependency Graph & Ledger-Backed Overall Readiness
- **Status**: `[x]` Implemented — Added `validate_feature_dependency_graph()` in `planner.py` and upgraded `parity_report.py` (`build_compatibility_ledger()` + `build_parity_report()`) to reject missing `depends_on` dependencies, detect DFS cycles, propagate transitive dependency blockers, verify `required_database_objects`, `required_state_boundaries`, and `required_framework_capabilities`, and enforce `compatibility_ledger` as a mandatory **10th gate** blocking `overall_status = "verified"` whenever any mandatory ledger entry remains unverified or blocked.
- **Priority**: P0

### 59. M38 — P0: End-to-End Composer Laravel PHP Migration to Generated Go & Rust on PostgreSQL 16
- **Status**: `[x]` Implemented (core CRUD/validation/transaction workflow; expanded Eloquent/events/queues/auth tracked in M39/M45/M46) — Added `engine/target-adapters/scaffold_target.py` generating framework-native **Laravel Go (`go.laravel.com`)** and **Laravel Rust (`laravel-rust`)** migrations (`.Length()`/`.length()`, `.Unique()`/`.unique()`, FKs, decimals, timestamps), models (Go `ID`/`UUID`/`CustomerID` initialisms, `numeric.Decimal`, `Timestamp`), typed input/validation structs (`validation.For` + `model.Unique` / `#[laravel::input]` + `unique`), transactional handlers (`db.TransactionValue` / `db::transaction`), API middleware headers (`Cache-Control: no-cache, private`, `Access-Control-Allow-Origin: *`), routes, and native feature tests (`tests.New` / `#[laravel::test]`) strictly from `.laravel-migrate/audit/{inventory,database}.json`. Verified end-to-end in `tests/test_m38_real_laravel_postgres_migration.py` against a live Composer-installed `laravel/laravel` PHP app on PostgreSQL 16 and fresh `laravel new --go` / `laravel new --rust` targets (`php artisan migrate --force`, `go run . migrate`, `cargo run -- migrate`, native Go/Rust test suites, `go test -race ./...`, `runner.py` differential + shadow replay across PHP ↔ Go ↔ Rust, `pg_catalog` schema/delta/sequence parity, storage & integration probes, and verified ledger-tracked gates).
- **Priority**: P0

### 60. M41 — P0: Live PHP/Target Dual-Traffic Coexistence & Post-Target-Write Rollback
- **Status**: `[x]` Implemented (shared PostgreSQL + Redis coexistence & HTTP rollback verification) — Added `verify_coexistence_and_rollback()` and CLI `coexist-verify` in `engine/deployment-generator/generator.py` (alongside optional `coexistence_verified` enforcement in `verify_cutover_rehearsal()`), proving live PHP pre-cutover write visibility in Target, concurrent interleaved PHP+Target writes on the same shared database, Target cutover writes, post-rollback PHP reads of Target-written rows, monotonic sequence continuity on post-rollback PHP writes, and optional live Redis (`PING`/`SET`/`GET`) roundtrips while emitting schema-v1 `rollback_verification` artifacts accepted by `state_manager.record_state_verification()`. Verified via offline fail-closed regression tests and live simultaneous Composer `laravel/laravel` PHP + compiled Go (`go.laravel.com`) + compiled Rust (`laravel-rust`) servers sharing PostgreSQL 16 (`No pending migrations` history coexistence) and Redis 7 in `tests/test_m41_dual_traffic_coexistence_and_rollback.py`.
- **Priority**: P0

### 61. M39–M50 — Prioritized Production Verification Backlog
- **Status**: `[x]` Implemented (`tests/test_m39_*` through `tests/test_m50_*`, `engine/differential-runner/runner.py`, `engine/deployment-generator/generator.py`, `engine/database-comparator/compare_database.py`, `engine/checkpoint-manager/state_manager.py`, `engine/migration-planner/planner.py`, `engine/target-adapters/scaffold_target.py`)
- **Priority**: P0–P2
- **Completed Scope**:
  - **M39 (P1)**: `[x]` Implemented — `generate_sanctum_middleware()`, `verify_sanctum_token_lifecycle()`, `parse_php_serialized_value()`, `inspect_laravel_session_row()`, `inspect_laravel_queue_job_payload()`, verified live with Composer Laravel + PostgreSQL 16 + Go/Rust (`tests/test_m39_sanctum_session_and_queue_e2e.py`).
  - **M40 (P1)**: `[x]` Implemented — Non-root `USER nonroot:nonroot` / `USER 10001:10001` Dockerfiles, 5-service Compose stack (`app`, `worker`, `scheduler`, `redis`, `db`), `verify_deployment_runtime(compose_up=True)` live container UID & DB/Redis checks (`tests/test_m40_compose_stack_and_non_root.py`).
  - **M43 (P1)**: `[x]` Implemented — `snapshot_mysql(ddl_freeze=True)` (`FLUSH TABLES WITH READ LOCK` + single `REPEATABLE READ` session), `_mysql_cli_conn()`, schema-qualified view/trigger normalization, `verify_mysql_rw_split_and_ddl_freeze()` tested live against MySQL 8.0.36 (`tests/test_m43_mysql_ddl_freeze_and_rw_split.py`).
  - **M44 (P1)**: `[x]` Implemented — `fsync` atomic state writes, `workspace_lock()` (`fcntl.flock` + PID metadata), `begin_feature_checkpoint()`, `complete_feature_checkpoint()`, `resume_from_crash()`, CLI `resume` & `lock-status` (`tests/test_m44_crash_recovery_and_locking.py`).
  - **M45 (P1)**: `[x]` Implemented — `verify_eloquent_semantics_contract()` & live PostgreSQL 16 + Composer Laravel Eloquent behavior tests (`SoftDeletes`, decimal/JSON/encrypted casts, scopes, polymorphic `morphMany`, `belongsToMany` pivots) (`tests/test_m45_m46_m47_db_eloquent_and_tenant_semantics.py`).
  - **M46 (P1)**: `[x]` Implemented — `verify_transaction_semantics_contract()` & live PostgreSQL 16 `SAVEPOINT`, `afterCommit` outbox, optimistic version check, and 4-thread `SELECT ... FOR UPDATE` concurrency invariant (`tests/test_m45_m46_m47_db_eloquent_and_tenant_semantics.py`).
  - **M47 (P1)**: `[x]` Implemented — `verify_worker_tenant_isolation()` & live PostgreSQL pooled `SET LOCAL app.tenant_id` -> `RESET` multi-tenant isolation checks (`tests/test_m45_m46_m47_db_eloquent_and_tenant_semantics.py`).
  - **M50 (P1)**: `[x]` Implemented — `orchestrate_dependency_verified_features()` topological gating & live orchestration verification (`tests/test_m50_and_m35_orchestration_and_semantics.py`).
  - **M42 (P2)**: `[x]` Implemented — End-to-end 6-archetype audit -> plan -> Go/Rust generation -> deployment generation -> Go compile benchmark (`tests/test_m42_m48_m49_corpus_frontend_and_ops.py`).
  - **M48 (P2)**: `[x]` Implemented — `verify_streaming_inertia_proxy_parity()` covering SSE/streaming, Inertia headers/versioning, `X-Forwarded-*` trusted proxy parity, signed uploads, and i18n/locale (`tests/test_m42_m48_m49_corpus_frontend_and_ops.py`).
  - **M49 (P2)**: `[x]` Implemented — `verify_ops_and_observability_continuity()` covering pool exhaustion, dependency failure degradation, secret rotation, trace correlation, and UTC timezone/clock sync (`tests/test_m42_m48_m49_corpus_frontend_and_ops.py`).

### 62. M51 — P0: Fix Source Drift Detection, Fail-Closed Crash Recovery & Locked State Mutations
- **Status**: `[x]` Implemented (`engine/checkpoint-manager/state_manager.py`, `tests/test_m51_m52_drift_locks_and_evidence.py`) — Unified canonical `has_drift` between `check_source_drift()` and `resume_from_crash()`, enforced fail-closed checks on missing/corrupt fingerprints and missing source dirs, added `compute_target_fingerprint()` / `check_target_drift()`, moved crash cleanup & recovery inside `workspace_lock()`, and routed `init_workspace`, `update_target`, `update_feature`, `update_milestone`, `approve_plan`, `propose_scope_change`, and `record_state_verification` through exclusive locks.
- **Priority**: P0

### 63. M52 — P0: Trusted Test-to-Boundary Mapping & Elimination of Caller-Supplied Verification Claims
- **Status**: `[x]` Implemented (`engine/checkpoint-manager/state_manager.py`, `tests/test_m38_real_laravel_postgres_migration.py`, `tests/test_m4_m6_planner_adapters_and_deployment.py`, `tests/test_m51_m52_drift_locks_and_evidence.py`) — Removed `checks_verified` parameter from `execute_state_probe()`, eliminated fakeable stdout JSON/summary regex trust, added nonce-guarded runner harness (`python-unittest`, `go test -json`, `pytest --junitxml`, `phpunit --log-junit`, `cargo test`), mapped executed passing test IDs via `register_probe_test_manifest()`, enforced zero skipped tests, verified negative fake-stdout failure cases, and replaced M38 directory-only storage checks with real upload/read/SHA-256 and signed-URL verification.
- **Priority**: P0

### 64. M53 — P0: Correct Primary Keys, Defaults, Nullability, Integer Validation & Composite Constraints
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`, `tests/test_m53_m54_m55_schema_validation_and_safe_writes.py`) — Separated DB nullability from Laravel validation rules (`nullable`, `sometimes`, `present`, `filled`, `prohibited`, `missing`, `required_if`, `required_with`), removed synthetic `rule.Required` and `rule.Min(1)` fallback rules, preserved UUID/ULID/string/composite primary keys independently of column `id`, preserved literal vs SQL expression (`db.Raw`, `.UseCurrent()`) defaults, and preserved composite unique constraints.
- **Priority**: P0

### 65. M54 — P0: Safe Toolkit-Owned Target Code Generation & Route Mapping Parity
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`, `tests/test_m53_m54_m55_schema_validation_and_safe_writes.py`) — Staged all generated files in `.laravel-migrate/generated/<kind>/` with SHA-256 manifest ownership tracking, unified diff conflict reporting, non-clobbering `laravel_migrate_generated.go` wrappers, automatic pre-overwrite backups (`allow_overwrite=True`), and explicit per-route status mappings (`implemented`, `intentionally_removed_with_approval`, `unsupported`, `unverified`).
- **Priority**: P0

### 66. M55 — P1: Full Schema Fidelity (Indexes, Composite/Cyclic FKs, Checks, Generated Columns & Types)
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`, `tests/test_m53_m54_m55_schema_validation_and_safe_writes.py`) — Added `_extract_indexes()`, `_normalize_foreign_keys()`, `_topological_table_order()`, `_select_migration_tables()`, and `_merge_extended_go_model()` preserving composite/partial/expression/include/sort/deferrable indexes, deferred `schema.Alter` composite & cyclic FKs, `CHECK` constraints, generated columns (`.StoredAs`/`.VirtualAs`), extended `FRAMEWORK_MANAGED_TABLES` (`users`, etc.), and Go/Rust type mappings (UUID/ULID, JSON/JSONB, DATE/TIME/TIMESTAMPTZ, BIGINT UNSIGNED, ENUM case-preserved, BYTEA, spatial, arrays), verified live via `go build ./...`.
- **Priority**: P1

### 67. M56 — P1: Deep M39 Session, Queue & Sanctum Parity
- **Status**: `[x]` Implemented (`engine/differential-runner/runner.py`, `engine/target-adapters/scaffold_target.py`, `tests/test_m56_m57_session_queue_sanctum_and_rollback.py`) — Made `parse_php_serialized_value()` enforce full-input consumption and lossless binary byte preservation/flagging, added `encode_php_serialized_value()` & `build_laravel_session_payload()`, failed closed on missing/non-dict `jobs.payload` commands, upgraded Go `RequireSanctumBearer(abilities...)` for abilities (`403`), expiration (`401`), deleted user (`401`), and `last_used_at`, and verified live PHP<->Go session handoff and failing queue job `failed_jobs` persistence.
- **Priority**: P1

### 68. M57 — P1: Full Production Rollback Rehearsal with Queue, Session & State Reconciliation
- **Status**: `[x]` Implemented (`engine/deployment-generator/generator.py`, `tests/test_m56_m57_session_queue_sanctum_and_rollback.py`) — Annotated `verify_coexistence_and_rollback()` with `post_target_write_php_reactivation_and_coexistence` scope note and added `rehearse_full_production_rollback()` verifying live routing cutover, target write + outbox creation, target process stop + port teardown check, PHP routing restore, outbox/queue reconciliation, session continuity, PHP DB mutation of target-created rows, monotonic sequence continuity, and Redis continuity.
- **Priority**: P1

### 69. M58 — P1: Required CI Matrix for M38–M60 Live Verification
- **Status**: `[x]` Implemented (`.github/workflows/ci.yml`, `scripts/ci_run_suite.py`) — Added structured CI runner (`--fail-on-skip` + `$GITHUB_STEP_SUMMARY` tables) and expanded GitHub Actions CI across `python-engine`, `go-framework` (including live M53–M55 & M42 Go builds), `rust-framework`, `live-postgres-docker-and-php-interop` (PostgreSQL 16 + Redis 7 + Docker + PHP 8.3 + Go + Rust + `laravel/installer` running M31–M60 with zero skips), and `live-mysql-integration` (MySQL 8.0.36 running M43 with zero skips).
- **Priority**: P1

### 70. M59 — P1: Large-Database Streaming Comparison & Bounded-Memory Parity
- **Status**: `[x]` Implemented (`engine/database-comparator/compare_database.py`, `tests/test_m59_m60_streaming_and_legacy_corpus.py`) — Added `stream_compare_tables()` and CLI `compare-stream` performing keyset-paginated chunked SHA-256 & row comparisons across SQLite and PostgreSQL with strict `peak_chunk_rows <= chunk_size` bounded memory, verified live across 1,050 SQLite rows (exact PK mismatch detection) and 1,200 PostgreSQL 16 rows.
- **Priority**: P1

### 71. M60 — P2: Complex Real-World Legacy Laravel Corpus Benchmark
- **Status**: `[x]` Implemented (`tests/test_m59_m60_streaming_and_legacy_corpus.py`) — Added multi-feature legacy ERP benchmark combining extended `users` table (`tenant_id`, `account_type`, `is_active`, composite unique), UUID PKs, FKs with `cascadeOnDelete`, nullable/conditional/signed integer validation (`min:-500`), `JSON`, Sanctum route group, queued jobs, webhook routes, safe generation, live `go build ./...`, and compatibility ledger checks.

---

## Verification & Parity Hardening (M61–M67)

### 72. M61 — P0: Real Live HTTP Storage & Inbound Webhook Parity Probes
- **Status**: `[x]` Implemented (`tests/test_m38_real_laravel_postgres_migration.py`) — Replaced M38 local-directory storage & static HMAC checks with real `POST /api/files`, `GET /api/files/signed`, and `POST /api/webhooks/orders` (`webhook_events` table, HMAC-SHA256 + constant-time verification, unique `event_id` idempotency) across Composer Laravel PHP and compiled Go/Rust targets, verifying live HTTP multipart upload, binary download, signed URL expiration/tamper `403`, cross-runtime PHP→Go/Rust signed URL verification, webhook `401`/`201`/`200` idempotency, and PostgreSQL side effects (`count = 1`).
- **Priority**: P0

### 73. M62 — P0: Fail-Closed Rollback Verification Callbacks
- **Status**: `[x]` Implemented (`engine/deployment-generator/generator.py`, `tests/test_m56_m57_session_queue_sanctum_and_rollback.py`) — Removed optimistic `None`-callback defaults in `rehearse_full_production_rollback()` (`reprocess_queue_fn`, `verify_session_fn`, `verify_schema_revert_fn`); missing callbacks now leave step flags `False`, populate `missing_callbacks`, set `status="unverified"`, `rollback_tested=False`, and `exit_code=1`, while live M57 rehearsals execute explicit schema-compatibility callbacks.
- **Priority**: P0

### 74. M63 — P0: Genuine Composer-Installed Laravel Legacy ERP Behavioral Parity Benchmark
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`, `tests/test_m59_m60_streaming_and_legacy_corpus.py`) — Fixed `_collect_rules_for_table()` underscored request normalization (`ledger_entries` matching `StoreLedgerEntryRequest.php`), excluded generated columns (`stored_as`/`generated_as`/`virtual_as`) from `writable_cols`, added Rust `#[key]` attribution for non-`id` primary keys, and added `test_m63_genuine_legacy_laravel_erp_behavioral_parity` running a real Composer-installed `laravel/laravel` PHP app and compiled Go target side-by-side against PostgreSQL 16 (shared accounts, ledger entries, HTTP `422` validation, `201` writes, SQLite→PG state comparison).
- **Priority**: P0

### 75. M64 — P1: Typed Conditional Validation & Fail-Closed Incomplete Foreign Key Metadata
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`, `tests/test_m53_m54_m55_schema_validation_and_safe_writes.py`) — Replaced string-assuming Go validation generation with type-aware expressions (`required_if`, `required_unless`, `required_with`, `required_without`, `required_without_all`, `exclude_if`, `exclude_unless`, `prohibited_if`, `prohibits`, decimal `min`/`max`, tenant-scoped/ignored `unique`) and removed `"id"` guessing in `_normalize_foreign_keys()`, marking incomplete/arity-mismatched foreign keys as `incomplete=True, status="unsupported"` with `UNSUPPORTED_INCOMPLETE_FK` markers.
- **Priority**: P1

### 76. M65 — P1: Live PostgreSQL 16 & MySQL 8 Schema Execution, Constraint Enforcement & Rollback
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`, `tests/test_m65_live_schema_execution.py`, `tests/test_m43_mysql_ddl_freeze_and_rw_split.py`) — Executed generated Go and Rust migrations live against PostgreSQL 16 (`lm_m65_go`, `lm_m65_rust`) and Go migrations against MySQL 8.0.36 (`lm_m65_mysql`), inspecting resulting catalogs (`snapshot_postgres`, `snapshot_mysql`), validating generated `abs_delta` columns, partial unique indexes (`WHERE deleted_at IS NULL`), `CHECK` constraints, composite FK rejections, Go vs Rust catalog comparison, and clean drop + re-migrate rollback.
- **Priority**: P1

### 77. M66 — P1: Cross-Engine, Composite-PK & Snapshot-Consistent Streaming Database Comparison
- **Status**: `[x]` Implemented (`engine/database-comparator/compare_database.py`, `tests/test_m59_m60_streaming_and_legacy_corpus.py`, `tests/test_m43_mysql_ddl_freeze_and_rw_split.py`) — Upgraded `stream_compare_tables()` and `compare-stream` CLI (`--source-driver`, `--target-driver`, composite `--pk`) with independent source/target engines (`sqlite`, `pgsql`, `mysql`), lexicographic composite keyset cursors, persistent repeatable-read snapshot sessions (`sqlite_snapshot_tx`, `pgsql_repeatable_read_read_only`, `mysql_repeatable_read_consistent_snapshot`), `boolean_columns` normalization, and empty-table fail-closed `ValueError` rejection, verified live across SQLite↔PostgreSQL, SQLite↔MySQL, and MySQL↔MySQL.
- **Priority**: P1

### 78. M67 — P1: Configurable Inventory-Derived Fingerprints, Rust Schema Parity & All-Job `--fail-on-skip` CI
- **Status**: `[x]` Implemented (`engine/checkpoint-manager/state_manager.py`, `tests/test_m51_m52_drift_locks_and_evidence.py`, `tests/test_m67_rust_schema_parity.py`, `scripts/ci_run_suite.py`, `.github/workflows/ci.yml`) — Added `_resolve_fingerprint_patterns()` (honoring `.laravel-migrate/fingerprint-config.json` and `audit/inventory.json` `custom_source_dirs` like `Modules/`, `packages/`, `src/`, plus YAML/TOML/JSON/Makefile/scripts/SQL/certs), `_compute_nonsecret_config_digest()` with secret redaction, Rust complex schema/deferred FK/generated-column parity (`cargo check`), per-suite test count publishing, `--exclude-tests`, and `--fail-on-skip` enforcement across all 5 CI jobs (`python-engine`, `go-framework`, `rust-framework`, `live-postgres-docker-and-php-interop`, `live-mysql-integration`).
- **Priority**: P1

---

## Practical Legacy Production Cutover & 3-Way Runtime Switching Parity (M68–M73)

Senior Laravel engineering review of practical drop-in cutover requirements where customers see zero difference switching across **PHP ↔ Go ↔ Rust** in production:

### 79. M68 — P0: Deep Legacy PHP Source Audit (Array/Inline Validation, Schema Dumps & Resource Mapping)
- **Status**: `[x]` Implemented (`engine/source-analysis/audit_laravel.py`)
- **Practical Gaps Identified**:
  - `RULE_ENTRY_RE` misses standard Laravel array-syntax rules (`['required', 'string', 'max:255', Rule::unique(...)->ignore(...)]`), multiline arrays, and inline controller `$request->validate([...])` / `Validator::make(...)` calls.
  - `database/schema/*.sql` dumps (`schema_dumps`) are listed but not parsed into baseline `effective_schema` before replaying incremental `migrations`, leaving schema-dumped legacy apps incomplete.
  - `_parse_blueprint_operations()` omits `->default(...)`, `->useCurrent()`, `->storedAs(...)`/`->virtualAs(...)`, `->unsigned()`, enum value lists, named composite unique/index definitions, composite FKs, and `DB::statement` `CHECK` constraints.
  - Routes do not capture linked controller actions (`index`/`show`/`store`/`update`/`destroy`), pagination style (`paginate`/`simplePaginate`/`cursorPaginate`), or explicit route-key bindings (`{order:slug}`).
- **Acceptance Criteria**: Accurately extracts array & inline validation rules, merges `database/schema/*.sql` dumps chronologically with subsequent migrations, preserves Blueprint defaults/generated columns/composite FKs/enums/checks, and maps resource controller actions + pagination metadata cleanly.

### 80. M69 — P0: Full Customer-Identical HTTP Resource Lifecycle, `$hidden`, `SoftDeletes`, Pagination, Errors & Auth Wiring
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`)
- **Practical Gaps Identified**:
  - `scaffold_target.py` only emits `Index` (`GET /{tbl}`) and `Store` (`POST /{tbl}`), missing `Show` (`GET /{tbl}/{id}`), `Update` (`PUT`/`PATCH /{tbl}/{id}`), `Destroy` (`DELETE /{tbl}/{id}`), and `/up` + `/health` endpoints.
  - Model `hidden` fields (`$hidden = ['password', 'remember_token']`) are not redacted (`json:"-"` in Go, `#[serde(skip_serializing)]` in Rust), risking credential/secret leaks.
  - `SoftDeletes` tables/models (`deleted_at`) do not filter `deleted_at IS NULL` on reads/updates or perform soft deletes on `DELETE`.
  - `Index` always returns `{ "<tbl>": [...] }` instead of Laravel `{ "data": [...], "links": ..., "meta": ... }` pagination envelopes and `JsonResource` projections, and lacks `auth:sanctum` middleware auto-wiring and `tenant_id` scoping.
  - Laravel JSON error envelopes (`401`, `403`, `404`, `422`) and `Rule::unique(...)->ignore(id)` update validation are incomplete.
- **Acceptance Criteria**: Go and Rust generators both emit `Index`, `Show`, `Store`, `Update`, `Destroy`, `/up`, and `/health`; enforce `$hidden`, `SoftDeletes`, pagination envelopes, Sanctum middleware on protected routes, tenant isolation, update unique-ignore validation, and standardized Laravel JSON errors; compile cleanly via `go build ./...` and `cargo check`.

### 81. M70 — P0: Async Commands/Jobs/Scheduler Generation, Traffic-Switching Gateway & 3-Way Runtime Runner
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`, `engine/deployment-generator/generator.py`, `engine/differential-runner/runner.py`)
- **Practical Gaps Identified**:
  - Audited Artisan commands, `ShouldQueue` jobs (`tries`, `queue`), and schedules (`cron`/`withoutOverlapping`/`onOneServer`) produce zero native Go/Rust code stubs.
  - Deployment generator lacks a unified traffic-switching reverse proxy (`deployment/gateway/nginx.conf`, `deployment/gateway/switch-backend.sh`, `deployment/docker-compose.coexistence.yml`) enabling atomic production switching across `php | go | rust` and safe `X-Backend-Target` dark-launch routing.
  - Differential runner lacks a built-in 3-way parity comparator (`compare_three_way_runtimes()`) and mid-session cross-backend handoff verifier (`PHP -> Go -> Rust -> PHP` sharing PostgreSQL + Redis + Storage).
- **Acceptance Criteria**: Native Go/Rust commands/jobs/schedule scaffolds generated when audited; gateway switcher configs + coexistence compose stack generated and syntax/health validated; `compare_three_way_runtimes()` proves identical responses and mid-session state continuity across PHP, Go, and Rust.

### 82. M71 — P1: Production Switch Readiness Gate (`switch_readiness`)
- **Status**: `[x]` Implemented (`engine/reporting/parity_report.py`)
- **Acceptance Criteria**: `compatibility-ledger.json` and `parity-report.json` evaluate and enforce `switch_readiness` across route CRUD/auth/$hidden/SoftDeletes coverage, 3-way/differential equivalence, gateway switcher readiness, bidirectional session/crypto/signed-URL portability, and database parity.

### 83. M72–M73 — P0: Full-Stack Legacy Production Switch Benchmark (PHP ↔ Go ↔ Rust Live 3-Way Cutover Proof)
- **Status**: `[x]` Implemented (`tests/test_legacy_cutover_audit_and_gateway.py`, `tests/test_toolchain_go_legacy_crud_compile.py`, `tests/test_toolchain_rust_legacy_crud_compile.py`, `tests/test_live_three_way_production_switch.py`)
- **Acceptance Criteria**: Offline unit/compile suite passes `--fail-on-skip`; live benchmark migrates a Composer-installed `laravel/laravel` app (`database/schema/*.sql` dump + incremental migrations + `$hidden` + `SoftDeletes` + array/inline FormRequests + full CRUD `apiResource` + pagination + Sanctum auth + `$2y$` password hashing + queued job + scheduled task) to compiled Go & Rust targets sharing PostgreSQL 16 and Redis 7, executing identical 3-way requests (`PHP == Go == Rust`) and mid-session switching (`PHP -> Go -> Rust -> PHP`).

---

## Phase 11 — Senior-Laravel Practical Legacy Parity, Auth/Crypto/HTML Fidelity & Dual-Target Cutover (M74–M79)

Senior Laravel engineering review of remaining real-world gaps when migrating an old, multi-year Laravel PHP production app to **both** Go and Rust so customers see zero visible difference:

### 84. M74 — P0: Legacy PHP Audit Completeness (`audit_laravel.py` & `package_advisor.py`)
- **Status**: `[x]` Implemented (`engine/source-analysis/audit_laravel.py`, `engine/source-analysis/package_advisor.py`)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
  - `engine/source-analysis/package_advisor.py`
- **Practical Gaps Identified**:
  - Legacy Laravel 5–10 `Route::group(['prefix' => ..., 'middleware' => ...], fn)`, `Route::controller(...)->group(...)`, `Route::match([...], ...)`, `Route::view(...)`, `->name(...)`, `->where(...)`, and route-model binding keys (`{order:slug}`) are missed or stripped.
  - Controller-level middleware in `__construct()` (`$this->middleware(...)->only/except(...)`) and Laravel 11+ `HasMiddleware::middleware()` are not merged into route `middleware` lists, risking public exposure of auth-gated endpoints.
  - Legacy `app/Http/Kernel.php` middleware aliases/groups and route-to-Blade/Inertia view mappings (`view(...)`, `Inertia::render(...)`) are not extracted.
  - `_parse_blueprint_operations()` & `parse_migration_timeline()` miss `Schema::connection(...)`, legacy `increments`/`bigIncrements`/`mediumIncrements`/`smallIncrements`/`tinyIncrements`, `foreignIdFor`, `ipAddress`/`macAddress`/`year`/`tinyText`/`binary`/`unsignedDecimal`/`nullableTimestamps`, quote-safe statement splitting, and `dropForeign`/`dropIndex`/`dropUnique`/`renameIndex`/`dropPrimary`/`dropSoftDeletes`.
  - `inspect_requests_and_policies()` omits model `getRouteKeyName()`, `$guarded`, `$perPage`, `scope*`, accessors/mutators, and Eloquent relationships (`belongsTo`/`hasMany`/`hasOne`/`belongsToMany`).
  - `PACKAGE_REGISTRY` misses common legacy packages (`laravel/passport`, `spatie/laravel-medialibrary`, `spatie/laravel-data`, `spatie/laravel-query-builder`, `spatie/laravel-backup`, `barryvdh/laravel-dompdf`, `maatwebsite/excel`, `predis/predis`, `sentry/sentry-laravel`, `filament/filament`, `laravel/telescope`, `laravel/pulse`).
- **Acceptance Criteria**: Accurately extracts legacy route groups, controller `__construct`/`HasMiddleware` middleware, route keys, Kernel aliases, Blade/Inertia route mappings, legacy Blueprint operations + index/FK drops, model scopes/relations/route keys, and expanded Composer package guidance.

### 85. M75 — P0: SQL Dump Parser Hardening & Squashed Schema Ordering (`compare_database.py` & `scaffold_target.py`)
- **Status**: `[x]` Implemented (`engine/database-comparator/compare_database.py`, `engine/target-adapters/scaffold_target.py`)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/database-comparator/compare_database.py`
  - `engine/target-adapters/scaffold_target.py`
- **Practical Gaps Identified**:
  - `parse_sql_ddl_schema()` throws `KeyError: 'from'` when sorting composite `FOREIGN KEY (a, b) REFERENCES ...` inside `CREATE TABLE`, misses `ALTER TABLE ... ADD CONSTRAINT ... UNIQUE / CHECK` emitted by `pg_dump`, and mishandles PostgreSQL `::type` default casts and MySQL `/*!...*/` / key prefix lengths.
  - `scaffold_target.py` assigns `2026_12_05_*` timestamps to squashed `database/schema/*.sql` tables while keeping older `2025_*` timestamps on incremental migrations, causing fresh `laravel migrate` to fail when incremental migrations reference squashed parent tables.
- **Acceptance Criteria**: Composite FKs, `pg_dump` `ALTER TABLE ... UNIQUE/CHECK`, `::type` casts, and MySQL dump prefixes parse without error; squashed baseline tables are emitted strictly before the earliest incremental PHP migration.

### 86. M76 — P0: Rust & Go Auth/Tenant/Routing/Envelope/Crypto Parity (`scaffold_target.py`)
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/target-adapters/scaffold_target.py`
- **Practical Gaps Identified**:
  - Rust `update()` disables tenant filtering (`include_request_tenant=False`), creating a cross-tenant IDOR gap compared to Go and Rust `show`/`destroy`.
  - Rust `require_sanctum_bearer` omits `users` existence verification and `abilities` (`403`) checks present in Go `RequireSanctumBearer`, and Rust `index()` hardcodes `paginate(15)` ignoring `?per_page=`.
  - API sub-prefixes (`/api/v1/orders`) and custom route keys (`{order:slug}` / `getRouteKeyName()`) are flattened to `/api/{tbl}/{id}`, `$visible` whitelists and `$casts` (`boolean`) are ignored, and `Index` non-paginated `JsonResource` collections return `{"<tbl>": ...}` instead of `{"data": ...}`.
  - Audited `encrypted` casts/`Crypt::`, `URL::temporarySignedRoute`, Sanctum `/login`+`/logout`+`/user`, custom routes, Policies, and inbound HMAC webhooks emit no native Go/Rust runtime helpers or compilable stubs.
- **Acceptance Criteria**: Go and Rust targets both enforce tenant scoping across all CRUD methods, full Sanctum parity (`abilities`, `expires_at`, deleted-user check), exact sub-prefixes and route keys, `$visible` + `$casts` + `JsonResource` envelopes, native `Crypt`/signed-URL/auth helpers when audited, and compilable stubs for custom routes, policies, and webhooks.

### 87. M77 — P0: HTML/Blade/Inertia/Error Parity & Auto-Synthesized 3-Way Specs (`capture.py` & `runner.py`)
- **Status**: `[x]` Implemented (`engine/behaviour-capture/capture.py`, `engine/differential-runner/runner.py`)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/behaviour-capture/capture.py`
  - `engine/differential-runner/runner.py`
- **Practical Gaps Identified**:
  - `runner.py` lacks normalized HTML/Blade and Inertia parity comparison (origin-normalized `Location` redirects, CSRF `_token` / Vite hash stripping, `<title>`/form/marker checks, `X-Inertia` `component`/`props` comparison).
  - `capture.py` `from-audit` produces only static skeletons and requires manual `scenarios.json` / `--handoff-file` authoring before running `runner.py --three-way`.
- **Acceptance Criteria**: `runner.py` evaluates normalized HTML/Blade, redirect, and Inertia parity inside `evaluate_response()` and `compare_three_way_runtimes()`; `capture.py synth-three-way` deterministically generates runnable 3-way request and handoff specs from `audit/inventory.json` and `audit/database.json`.

### 88. M78 — P1: Dual-Target (`PHP ↔ Go ↔ Rust`) Unified Report & Modernized Skills (`parity_report.py`, `skills/{migrate,verify}/SKILL.md`)
- **Status**: `[x]` Implemented (`engine/reporting/parity_report.py`, `skills/migrate/SKILL.md`, `skills/verify/SKILL.md`)
- **Priority**: P1 (High)
- **Target Files**:
  - `engine/reporting/parity_report.py`
  - `skills/migrate/SKILL.md`
  - `skills/verify/SKILL.md`
- **Practical Gaps Identified**:
  - `parity_report.py` only surfaces the single `active_target`, lacking a unified `dual_target_summary` when migrating to **both** Go and Rust simultaneously.
  - `skills/migrate/SKILL.md` and `skills/verify/SKILL.md` omit `scaffold_target.py`, `state_manager.py run-state-probe`/`verify-state`, `compare-stream`, `runner.py --three-way`, `coexist-verify`, `verify --verify-runtime`, and `switch_readiness`.
- **Acceptance Criteria**: `parity-report.{json,md}` and `compatibility-ledger.json` emit `dual_target_summary` when both Go and Rust targets exist; `migrate` and `verify` skills reflect the complete M1–M78 workflow.

### 89. M79 — P1: Practical Legacy Parity Test Suite & Toolchain Verification (`tests/`)
- **Status**: `[x]` Implemented (`tests/test_practical_legacy_parity.py`, `tests/test_toolchain_go_legacy_crud_compile.py`, `tests/test_toolchain_rust_legacy_crud_compile.py`)
- **Priority**: P1 (High)
- **Target Files**:
  - `tests/test_practical_legacy_parity.py` (new)
  - `tests/test_toolchain_go_legacy_crud_compile.py`
  - `tests/test_toolchain_rust_legacy_crud_compile.py`
- **Acceptance Criteria**: Unit tests cover all M74–M78 fixes, Go (`go build ./...` / `go vet ./...`) and Rust (`cargo check --tests`) compile generated targets cleanly with zero regressions, and `ci_run_suite.py --fail-on-skip` passes.

---

## Phase 12 — Dynamic Capability-Driven Package Advisor & Planning-Time Ecosystem Verification (M80)

### 90. M80 — P0: Replace Static Third-Party `PACKAGE_REGISTRY` with Source Capability Extraction, Dynamic Discovery & Deterministic Verification
- **Status**: `[x]` Implemented (`engine/package-advisor/`, `engine/source-analysis/package_advisor.py`, `engine/source-analysis/audit_laravel.py`, `engine/migration-planner/planner.py`, `skills/{audit,plan}/SKILL.md`, `agents/package-compatibility-analyst.md`)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/package-advisor/{analyzer,discovery,verification,recommendation,report}/*.py`
  - `engine/source-analysis/package_advisor.py`
  - `engine/source-analysis/audit_laravel.py`
  - `engine/migration-planner/planner.py`
  - `skills/audit/SKILL.md`, `skills/plan/SKILL.md`, `agents/package-compatibility-analyst.md`
- **Practical Gaps Identified**:
  - A large hardcoded third-party `PACKAGE_REGISTRY` maps Laravel packages (e.g. `laravel/cashier`, `laravel/socialite`, `laravel/scout`, `spatie/laravel-permission`, `barryvdh/laravel-dompdf`) to static Go/Rust names that grow stale, ignore how the app actually uses the package, omit maintenance/security/license/toolchain checks, and only run once at initial audit time.
- **Acceptance Criteria**:
  - Remove hardcoded third-party `PACKAGE_REGISTRY` alternative mappings while retaining only core first-party Laravel/runtime rules (`CORE_FRAMEWORK_RULES`).
  - Extract actual PHP source imports, traits, methods, config drivers, and tables via `analyzer/{composer,usage_scanner,capability_extractor}.py`.
  - Provide deterministic discovery & verification adapters for `pkg.go.dev`, `proxy.golang.org` (`@latest` + `.mod`), `crates.io`, `docs.rs`, GitHub API, `OSV.dev`, and `ClearlyDefined`, evaluating the 10 mandatory criteria cleanly and marking missing evidence `unverified`.
  - Run package discovery/verification at **planning time** (`planner.py`), save immutable `package-discovery-evidence.json` + `diff_vs_audit`, lock via `approve-plan`, and enforce zero dependency edits before approval.

### 91. M81 — P1: Future-Proof Extensibility & Pluggable Target/Provider Registries (`target_registry.py`, `providers.py`, `state_manager.py`, `parity_report.py`, `compare_database.py`, `generator.py`)
- **Status**: `[x]` Implemented (`tests/test_future_proof_architecture.py`)
- **Priority**: P1 (High)
- **Architectural Limitations Addressed**:
  - Closed-world `go`/`rust` branching in project discovery, framework intelligence, quality gates, security scanning, and state management; single-provider GitHub/OSV/proxy lock-in; fixed `app/` scanning missing modular `autoload.psr-4` layouts; silent `verified` fallbacks in compatibility scoring and Dockerfile toolchain detection; flat `package_decisions` without evidence hashes; and hardcoded streaming database driver checks.
- **Acceptance Criteria**: Declarative target profiles (`.laravel-migrate/targets/*.json` / `register_target_profile()`), pluggable ecosystem/GitLab-enabled VCS/advisory providers + `GOPROXY` support, dynamic `AGENTS.md` quality gates, PSR-4 modular source scanning + `.laravel-migrate/capability-rules.json`, strict `unverified` defaults on missing integration/migration-cost/toolchain evidence, immutable `decision_records` + `package_decision_audit`, and `register_streaming_driver()` all verified via `tests/test_future_proof_architecture.py`.

---

## Phase 13 — Senior-Laravel Customer-Identical Legacy Parity (`M82–M86`)

Senior Laravel production review of remaining practical gaps when migrating multi-year PHP Laravel applications to **both** Go and Rust so end customers experience zero visible difference:

### 92. M82 — P0: Legacy Redirects, Fallbacks, CORS Policies, Query Filters/Sorts & `Tz` Migrations Audit (`audit_laravel.py`)
- **Status**: `[x]` Implemented (`engine/source-analysis/audit_laravel.py`)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
- **Practical Gaps Identified**:
  - `ROUTE_CALL_RE` and `inspect_routes_static()` omit `Route::redirect(...)`, `Route::permanentRedirect(...)`, `Route::fallback(...)`, and `Route::resources([...])` / `Route::apiResources([...])`, losing legacy SEO redirects (`301`/`302`) and SPA catch-all routes.
  - `inspect_controller_actions()` and `inspect_requests_and_policies()` omit query filter/sort parameters (`$request->query(...)`, `$request->input(...)`, `AllowedFilter`, `->orderBy(...)`), eager loads (`->with(...)`), and `FormRequest::messages()` / `attributes()` custom validation messages.
  - `inspect_config_frontend_and_queries()` records `cors_supports_credentials` as a bare boolean without extracting `allowed_origins`, `allowed_methods`, `allowed_headers`, `exposed_headers`, or `paths` from `config/cors.php`.
  - `_parse_blueprint_operations()` omits `dateTimeTz`, `timestampTz`, and `$table->timestamps(0)` / `$table->softDeletesTz()` variants common in legacy PostgreSQL migrations.
- **Acceptance Criteria**: Accurately extracts `Route::redirect`/`permanentRedirect`/`fallback`/`resources`, controller filter/sort/eager-load hints, `FormRequest` custom `messages()`/`attributes()`, `config/cors.php` allowlist policy fields, and `Tz`/precision column migrations without modifying source PHP files.

### 93. M83 — P0: Rust Update Uniqueness, Sanctum Auth Endpoints, Credentialed CORS, Filters/Sorts & Web/Redirect Routing (`scaffold_target.py`)
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/target-adapters/scaffold_target.py`
- **Practical Gaps Identified**:
  - Rust `Update{Model}` silently drops `unique(...)` validation (`scaffold_target.py`), causing duplicate updates to fail with `500` DB constraint errors instead of `422` `{message, errors}` (`unique("tbl", "col", ignore = route::<Model>("id"))`).
  - Sanctum bearer verification middleware (`RequireSanctumBearer` / `require_sanctum_bearer`) and password helpers are generated, **but neither Go nor Rust generates `POST /api/login`, `POST /api/logout`, or `GET /api/user`** endpoints issuing PHP-compatible `{id}|{plainText}` SHA-256 `personal_access_tokens` rows.
  - Generated API routers hardcode `Access-Control-Allow-Origin: *` and omit `OPTIONS` preflight handling, breaking Sanctum SPA / credentialed browser requests when `config/cors.php` enables `supports_credentials = true`.
  - Generated `Index` handlers ignore URL query filters (`?col=val`) and `?sort=-col`/`?sort=col`, omit `SoftDeletes` restore/trashed routes when controllers use `withTrashed`/`restore`, and skip emitting `routes/web` / redirect / fallback / custom non-CRUD stubs.
  - Go model sample tests emit `"GEN-101"` for `json.RawMessage` columns instead of valid `{}` JSON bytes.
- **Acceptance Criteria**: Rust `Update` enforces `unique(..., ignore = route::<Model>("id"))`; Go & Rust both generate compilable `POST /api/login`, `POST /api/logout`, and `GET /api/user` Sanctum auth handlers when Sanctum is audited; CORS middleware enforces origin-allowlist + `Allow-Credentials: true` + `OPTIONS 204` when `cors_supports_credentials` is set; resource `Index` supports safe whitelisted filters + `?sort=`; redirect/fallback/web/custom stubs compile cleanly under `go build`, `go vet`, and `cargo check --tests`.

### 94. M84 — P0: Stateful HTML/CSRF Capture Extraction, ISO-8601 Time Policy & Authenticated 3-Way Parity (`contracts.py`, `capture.py`, `runner.py`)
- **Status**: `[x]` Implemented (`engine/contract-store/contracts.py`, `engine/behaviour-capture/capture.py`, `engine/differential-runner/runner.py`)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/contract-store/contracts.py`
  - `engine/behaviour-capture/capture.py`
  - `engine/differential-runner/runner.py`
- **Practical Gaps Identified**:
  - `HttpSessionClient.execute()` lacks `csrf:` (HTML hidden `_token` / `<meta name="csrf-token">`) and `regex:` extractors needed to capture and replay legacy stateful Blade form flows (`GET /login -> POST /login`).
  - `capture.py synth-three-way` hardcodes `/api/{tbl}` ignoring versioned sub-prefixes (`/api/v1/{tbl}`), skips authenticated CRUD handoff steps when endpoints require `auth:sanctum`, and omits `Route::redirect` `301`/`302` and `Accept: application/json` vs `text/html` auth content-negotiation checks.
  - `runner.py` lacks a `datetime_iso8601` policy mode to normalize identical timestamps differing only in subsecond precision or `+00:00` vs `Z`, and does not clear bearer headers cleanly after `/logout` steps in 3-way handoff sequences.
- **Acceptance Criteria**: Stateful `csrf:`/`regex:` captures work end-to-end; `synth-three-way` honors exact API sub-prefixes, synthesizes login -> authenticated handoff -> logout -> revoked `401` flows, and includes redirects; `runner.py` supports `datetime_iso8601` instant equivalence cleanly.

### 95. M85 — P1: Wildcard CORS Credentials Security Gate & Switch Readiness Coverage (`security_scan.py`, `parity_report.py`)
- **Status**: `[x]` Implemented (`engine/target-adapters/security_scan.py`, `engine/reporting/parity_report.py`)
- **Priority**: P1 (High)
- **Target Files**:
  - `engine/target-adapters/security_scan.py`
  - `engine/reporting/parity_report.py`
- **Practical Gaps Identified**:
  - `security_scan.py` does not flag `Access-Control-Allow-Origin: *` in Go/Rust handlers or routes when `audit/inventory.json` indicates `cors_supports_credentials = true`.
  - `parity_report.py` `_compute_switch_readiness()` does not surface auth endpoint / redirect / custom-route coverage metrics explicitly.
- **Acceptance Criteria**: `security_scan.py` blocks wildcard CORS on credentialed apps while passing origin-allowlisted CORS; `parity_report.py` records extended cutover route/CORS readiness checks without breaking existing schemas.

### 96. M86 — P1: Zero-Difference Legacy Parity & Dual-Toolchain Verification (`tests/`)
- **Status**: `[x]` Implemented (`tests/test_practical_legacy_parity.py`, `tests/test_toolchain_go_legacy_crud_compile.py`, `tests/test_toolchain_rust_legacy_crud_compile.py`)
- **Priority**: P1 (High)
- **Target Files**:
  - `tests/test_practical_legacy_parity.py`
  - `tests/test_toolchain_go_legacy_crud_compile.py`
  - `tests/test_toolchain_rust_legacy_crud_compile.py`
- **Acceptance Criteria**: Dedicated offline unit tests plus live `go build ./...`, `go vet ./...`, and `cargo check --tests` checks verify every M82–M85 capability end-to-end with zero skipped or failed tests.

---

## Phase 14 — Deep Legacy Monolith, Authorization/Throttling, Storage, Serializer & Cutover Fidelity (`M87–M91`)

Second-pass battle-tested Laravel architect audit addressing real-world Laravel 5–11 monolith/SPA/API edge cases that still cause silent production regressions after switching customers from PHP to Go & Rust:

### 97. M87 — P0: Legacy `app/` Model Discovery, Resource `only/except`, `withoutWrapping`, Policies & `app.timezone` (`audit_laravel.py`)
- **Status**: `[x]` Implemented (`engine/source-analysis/audit_laravel.py`)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
- **Practical Gaps Identified**:
  - `inspect_requests_and_policies()` scans only `app/Models/*.php`, missing all models in older Laravel 5/6/7 projects where `User.php` / `Order.php` / `Invoice.php` live directly under `app/`. Also omits legacy `$dates` array properties alongside `$casts`.
  - `inspect_routes_static()` expands all 5/7 actions for `Route::resource` / `Route::apiResource` even when `->only([...])` or `->except([...])` explicitly restricts them, and ignores nested `customers.orders` dotted resource names.
  - `app/Providers/*ServiceProvider.php` is not scanned for `JsonResource::withoutWrapping()`, `Gate::policy(Model::class, Policy::class)`, or `Schema::defaultStringLength(...)`.
  - `config/app.php` `timezone` and `locale` / `fallback_locale` are omitted, risking silent UTC vs local timezone shifts.
- **Acceptance Criteria**: Accurately discovers top-level `app/*.php` Eloquent models + `$dates`, enforces `->only()`/`->except()` on resource routes, extracts `withoutWrapping`/`Gate::policy` bindings, and records `app_timezone`/`app_locale` from `config/app.php`.

### 98. M88 — P0: Real RBAC/Rate-Limit Middleware, `/sanctum/csrf-cookie` & `JsonResource` Wire Projections (`scaffold_target.py`)
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/target-adapters/scaffold_target.py`
- **Practical Gaps Identified**:
  - Generated policy files return hardcoded `true`, and `role:` / `permission:` / `can:` / `throttle:` middleware on audited routes receive zero middleware enforcement in Go or Rust (exposing admin routes as `200` instead of `403` and omitting `429 Retry-After` + `X-RateLimit-*`).
  - SPAs using stateful Sanctum (`sanctum_stateful_configured` / `cors_supports_credentials`) lack `/sanctum/csrf-cookie` (`204` setting `XSRF-TOKEN` `SameSite=Lax`).
  - Models with explicit `JsonResource` `wire_keys` or `JsonResource::withoutWrapping()` don't emit wire-projection helpers or honor unwrapped payloads.
- **Acceptance Criteria**: Generates compilable Go & Rust `rbac` (`403` `{message}`) and `throttle` (`429` `Retry-After` + `X-RateLimit-*`) middleware wired onto matching routes, `/sanctum/csrf-cookie` when stateful SPA cookies are configured, and `JsonResource` `wire_keys` projection helpers + `withoutWrapping` handling.

### 99. M89 — P1: Safe Storage/Signed-Download Handlers & Reverse-Proxy Trusted Config (`scaffold_target.py`, `generator.py`)
- **Status**: `[x]` Implemented (`engine/target-adapters/scaffold_target.py`, `engine/deployment-generator/generator.py`)
- **Priority**: P1 (High)
- **Target Files**:
  - `engine/target-adapters/scaffold_target.py`
  - `engine/deployment-generator/generator.py`
- **Practical Gaps Identified**:
  - Apps using `public` storage disks, file downloads, or `URL::temporarySignedRoute` emit no path-traversal-guarded storage download/serving handlers in Go or Rust.
  - `generator.py` `nginx.conf` omits `client_max_body_size` and `X-Forwarded-Prefix`, and `production.env.example` omits `APP_TIMEZONE` and `TRUSTED_PROXIES` parity variables.
- **Acceptance Criteria**: Generates path-traversal-safe Go & Rust storage download helpers + `/storage/{path}` routes when storage/downloads are audited; adds `client_max_body_size`, `X-Forwarded-Prefix`, `APP_TIMEZONE`, and `TRUSTED_PROXIES` to deployment artifacts cleanly.

### 100. M90 — P1: Query Arrays (`doseq`), `204` Empty Body, `set_unordered` Normalization & PG Sequence Resync (`contracts.py`, `runner.py`, `compare_database.py`)
- **Status**: `[x]` Implemented (`engine/contract-store/contracts.py`, `engine/differential-runner/runner.py`, `engine/database-comparator/compare_database.py`)
- **Priority**: P1 (High)
- **Target Files**:
  - `engine/contract-store/contracts.py`
  - `engine/differential-runner/runner.py`
  - `engine/database-comparator/compare_database.py`
- **Practical Gaps Identified**:
  - `HttpSessionClient` encodes list query parameters via flat `urlencode` instead of `doseq=True`, breaking PHP `status[]=a&status[]=b` filters.
  - `runner.py` does not verify empty bodies on `204 No Content` responses and lacks a `set_unordered` field policy for unordered JSON arrays (tags, roles).
  - `compare_database.py` detects PostgreSQL sequence skew but provides no deterministic `setval(pg_get_serial_sequence(...))` resync SQL generator for cutover runbooks.
- **Acceptance Criteria**: List query encoding (`doseq=True`), `204` zero-body assertions, `set_unordered` diffing, and PostgreSQL sequence resync SQL generation all pass unit tests.

### 101. M91 — P1: Deep Monolith & Cutover Toolchain Verification (`tests/`)
- **Status**: `[x]` Implemented (`tests/test_practical_legacy_parity.py`, `tests/test_toolchain_go_legacy_crud_compile.py`, `tests/test_toolchain_rust_legacy_crud_compile.py`)
- **Priority**: P1 (High)
- **Target Files**:
  - `tests/test_practical_legacy_parity.py`
  - `tests/test_toolchain_go_legacy_crud_compile.py`
  - `tests/test_toolchain_rust_legacy_crud_compile.py`
- **Acceptance Criteria**: Offline tests and live Go (`go build ./...`, `go vet ./...`) + Rust (`cargo check --tests`) compilation verify every M87–M90 capability cleanly with zero failures or skips.

---

## Phase 15 — Core Architecture, Dual-Target State & Toolchain Contract Fixes (`M92–M94`)

Third-pass senior architect audit findings blocking reliable dual-target (`PHP -> Go & Rust`) state coordination, dependency-ordered migration planning, and CLI/script parity:

### 102. M92 — P0: Dual-Target State Isolation, Crash-Resume & App-Root Guard Continuity (`state_manager.py`, `parity_report.py`, `safety-guard.py`, `discover.py`, `package_advisor.py`, `generator.py`)
- **Status**: `[x]` Implemented (target-scoped `plan_approvals`/checkpoints/fingerprints, unified toolchain version keys, `app-root` `.laravel-migrate/` safety exemptions, and `parity_report.py` schema reconciliation verified in M92 tests)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/checkpoint-manager/state_manager.py`
  - `engine/reporting/parity_report.py`
  - `hooks/scripts/safety-guard.py`
  - `engine/framework-intelligence/discover.py`
  - `engine/source-analysis/package_advisor.py`
  - `engine/deployment-generator/generator.py`
- **Practical Gaps Identified**:
  - `state_manager.py` (`approve_plan` L890–932, `check_plan_gate` L1024) stores singular `state["plan_approval"]`, merges prior target's `package_decisions` across targets, and overwrites `active_target` (breaking `check-plan-gate --target go` once Rust is approved), while `parity_report.py` (`_compute_dual_target_summary` L584, L593) reads plural `state["plan_approvals"][kind]["approved"]` — keeping `plan_approved` permanently `False`.
  - `state["features"]`, `in_flight_checkpoint`, `scope_changes`, `.laravel-migrate/verification/*.json`, and `.laravel-migrate/target-fingerprint.json` lack target scoping (`go` vs `rust`), causing Rust checkpoints/artifacts to overwrite Go; `record_framework_evidence` (L1055) writes without `workspace_lock` or `state_revision` increment to top-level `state["framework_evidence"]` while `parity_report.py` (L290) reads inside `state["features"][fname]`.
  - `resume_from_crash` (`state_manager.py:575`) reads `f["feature_id"]` while `planner.py:113` writes `"feature"`, returning `plan_order = []`; `parity_report.py` reads `feat.get("target_artifacts")` (`planner.py` writes `target_layout_hints`) and `effective_schema.get("tables")` (`audit_laravel.py` stores flat table dicts), misses nested `compare-all` CLI `schema.*` diffs, and ignores `blocked`/`unverified` `switch_readiness` or `package_decision_audit` in `overall_status` (nor propagates `blocked` upstream failures onto `"partially_verified"` features).
  - App-root mode (`discover.py:330-341`): `safety-guard.py:33-110` blocks writes inside `.laravel-migrate/` when nested inside `source_path`, walks only upward from `cwd` (blind inside sibling `../<app>-{go,rust}`), and checks single `plan_approval` without verifying `approval["target"] == edited_target`; `generator.py:53` hardcodes `target_dir.parent / ".laravel-migrate"`, and `discover.py:288` skips depth >1 / sibling re-discovery.
  - Toolchain key mismatch: `framework-intelligence/discover.py:85,114` writes `"language_version"`, whereas `planner.py:508` and `package_advisor.py:92` read `"toolchain_version"` / `"go_version"` / `"rust_version"`, forcing compatibility verification to `"unverified"`. `execute_state_probe` (`L1745`) runs with `cwd=ws` instead of target dir and lacks `--env` / `run_id` subsecond uniqueness (`L1799`).
- **Acceptance Criteria**: Support per-target `plan_approvals` + namespaced `(target, feature_id)` state, verification directories, and target fingerprints cleanly; fix `resume_from_crash` and all `parity_report.py` schema lookups; unify `language_version`/`toolchain_version`; exempt `.laravel-migrate/` in `app-root` mode and enforce per-target write/plan isolation in `safety-guard.py`.

### 103. M93 — P0: Domain-Accurate Feature Clustering, Dependency Graph & Package Verification Integrity (`planner.py`, `framework-intelligence/discover.py`, `package-advisor/*`)
- **Status**: `[x]` Implemented (bounded prefix+resource DAG clustering, dependency graph verification, per-ecosystem package evaluation without cross-bleed, semver/SPDX fixes, and SDK/lockfile parsing)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/migration-planner/planner.py`
  - `engine/framework-intelligence/discover.py`
  - `engine/project-discovery/discover.py`
  - `engine/package-advisor/{analyzer,discovery,verification,recommendation}/*.py`
- **Practical Gaps Identified**:
  - `planner.py` `_slug_from_uri` (L78-86) collapses all `/api/v1/*` into `"v1"`, `/api/v3/*` into `"v3"`, and `/admin/*` into `"admin"`; `_match_files` (L88-94) uses substring heuristics (`"order"` -> `BorderController`, `"id"`/`"up"` false-matching); domain features leave `depends_on`, `required_database_objects`, `required_state_boundaries`, and `required_framework_capabilities` empty (and `parity_report.py` only checks `queue_work`/`schedule_run`); `validate_feature_dependency_graph` raises before dead cycle-resolution code (`L568-577`), `frontend_inertia` emits Go paths for Rust, and `orchestrate_dependency_verified_features` (L778-869) is unwired from `main()` and drops `target_kind` in checkpoints.
  - Traditional Blade monoliths (`primary_stack == "blade"`), observers, event/listener bindings, custom middleware aliases, exception handlers, localization domains, raw SQL/DB objects, multi-DB/read-write split, and `not_resolved` runtime routes lack concrete feature plans/blockers; `planner.py` ignores `skills_index["area_mapping"]` and `api-capabilities.json`.
  - `framework-intelligence/discover.py` misparses `go.mod` `replace`/comment lines (`L75-82`), misses Rust `[workspace.dependencies]` / `rust-version.workspace = true`, omits parsed SDK APIs & `.agents/skills/*/SKILL.md` contents, extracts non-command markdown prose warnings (like `laravel migrate:fresh`) as executable quality gates, and blindly appends `npm run types:check`/`check`/`build` regardless of `package.json`.
  - `package-advisor`: `schemas.py:77-84` & `advisor.py:342-351` evaluate all ecosystems at once (a verified Go alternative marks a Rust plan `"verified"` with zero Rust candidates!) and bleed Go search queries into `crates.io` (`advisor.py:298`); `compatibility.py` fails `"1.25" >= "1.25.0"` (`_ver_tuple` L64) and marks `"verified"` even with GPL `"warning"` licenses/`"gaps_detected"`; `license.py:48-55` classifies `"MIT AND GPL-3.0"` as `"permissive"` and hardcodes `"crates.io"`; `rust_ecosystem.py` omits `dependency_count` (always `"unverified"` integration); `go_ecosystem.py` hits subpackage 404s; `usage_scanner.py` matches generic words (`Data`, `Resource`, `user`, `driver`, `'media'`) while skipping `tests/`, Facade aliases, inline FQCNs, and `autoload.files`; GitHub lacks caching.
- **Acceptance Criteria**: Route clustering groups by `(controller/resource, bounded prefix)`, populates accurate DAG `depends_on` + DB/state/capability requirements, plans Blade/observer/event/middleware/exception subsystems cleanly, evaluates packages per target without cross-ecosystem bleed or false `"verified"` promotion, fixes semver/SPDX/subpackage/GitHub-cache bugs, and parses live installed SDK docs/skills + lockfiles reliably.

### 104. M94 — P1: Unified Scripts, Hook Tool Coverage, Safe Quality Gates & Bulk Package Sign-Off (`hooks/`, `scripts/*.sh`, `skills/*/SKILL.md`, `adapter.py`, `hermes/`)
- **Status**: `[x]` Implemented (fail-closed cross-runtime hooks, consistent script/CLI flag forwarding, validated adapter commands, `--decisions-file` sign-off, expanded Hermes tools, and CI validation)
- **Priority**: P1 (High)
- **Target Files**:
  - `hooks/hooks.json`, `hooks/scripts/safety-guard.py`
  - `scripts/*.sh`, `scripts/capture-database.py`
  - `skills/*/SKILL.md`
  - `engine/target-adapters/adapter.py`
  - `engine/checkpoint-manager/state_manager.py`
  - `hermes/__init__.py`, `.github/workflows/ci.yml`
- **Practical Gaps Identified**:
  - `hooks.json` uses relative `./hooks/scripts/safety-guard.py` (fails outside repo CWD); `safety-guard.py` omits `write_to_file`/`replace_file_content`/`multi_replace_file_content`/`MultiEdit`/`replace`/`TargetFile`, omits `.laravel-migrate/` state-tampering protection, misses `1>`/`2>`/multi-`cd` redirects while false-positiving on `grep "DROP TABLE"`.
  - `scripts/verify-build.sh` ignores custom profiles/`AGENTS.md` gates; `scripts/capture-database.py` hardcodes SQLite; `scripts/verify-deployment.sh`, `scripts/inspect-framework.sh`, `scripts/detect-target.sh`, `scripts/snapshot-database.sh`, `scripts/install-agents.sh`, and `scripts/replay-tests.sh` omit critical engine flags (`--workspace`, `--audit-inventory`, `--target-cwd`, `--verify-runtime`, `--three-way`), fail on `mysql://` URIs, or skip Codex/Cursor/Hermes hook & `AGENTS.md` setup.
  - `adapter.py` runs `discovered_cmds` without validating against `command_prefixes` (nor `timeout`), omits `security_scan.py` & extended PHP runtime checks (`php-fpm`, sockets, scripts); `state_manager.py` lacks CLI commands for `begin/complete_feature_checkpoint`, `record/check_target_fingerprint`, and `--decisions-file`; `skills/*.md` omit required flags and `<plugin-root>/` path prefixes (`candidates.json` undocumented); `hermes/__init__.py` exposes only 2 tools and drops audit details; `.github/workflows/ci.yml` omits `agy/claude plugin validate` and Rust MySQL 8 tests.
- **Acceptance Criteria**: All hooks enforce fail-closed protection across every agent runtime & edit tool; all shell/Python wrappers pass consistent workspace/target/inventory flags; `adapter.py` validates discovered commands strictly against allowed prefixes; `approve-plan` supports `--decisions-file`; Hermes & CI cover the complete pipeline; all `SKILL.md` instructions work identically inside standalone or plugin runtimes.

---

## Phase 16 — Deep PHP Source Discovery, Validation & Config Completeness (`M95–M96`)

### 105. M95 — P0: Multi-Line Fluent Route Groups, `withRouting()`, Invokables & Resource Parameters (`audit_laravel.py`)
- **Status**: `[x]` Implemented (offset-sorted multiline/file route groups, `withRouting()`, invokables, `singleton`/`apiSingleton`, `PATCH`/`any`, namespace-qualified controllers, and artisan+static route reconciliation)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
- **Practical Gaps Identified**:
  - `_extract_group_blocks` (L406) uses `[^\n;]*?`, breaking every multi-line `Route::middleware(...)\n->prefix(...)\n->group(...)` chain, `use ($var)`/arrow-fn/file-based groups (`->group(base_path('routes/admin.php'))`), and appends fluent groups before `Route::group([...])` (`L571-579`) rather than sorting by offset — reversing nested prefixes (`/admin/v1` vs `/v1/admin`).
  - `_collect_route_files` (L470) has broken `base_path`/`__DIR__` regex syntax and misses modular domain route files.
  - `inspect_routes_static` (L503-692) hardcodes `/api` prefix only from exact filename (`routes/api_v2.php` treated as web), ignores Laravel 11/12 `bootstrap/app.php` `withRouting(apiPrefix: ...)` and Laravel 5–7 `RouteServiceProvider::$namespace`, misses `Route::singleton`/`apiSingleton`, `Auth::routes()`, chained starts (`Route::middleware(...)->get(...)`), `Route::domain()`, `->withoutMiddleware()`, `->scopeBindings()`, `->withTrashed()`, class-based `::class` middleware, invokable controllers (`FooController::class` without `@__invoke`, bypassing `only`/`except`), and truncates `stmt_tail` at inner closure semicolons (`;`).
  - `RESOURCE_ACTIONS` omits `PATCH` on `update`; `Route::redirect` hardcodes `GET` instead of `any`; resource routes hardcode `/{id}` instead of singularized params (`/{user}`), naive-singularize irregular nouns (`categories` -> `categorie`), omit default `resource.action` route names, ignore `->parameters()`/`->names()`/`->shallow()`/`->scoped()`, collide identically named controllers across namespaces (`Admin\UserController` vs `Api\UserController`), `_inspect_routes_artisan` runs twice while dropping static route metadata and `APP_KEY`, and `reconcile_source_and_runtime` compares `observed_in_execution` (always `[]`).
- **Acceptance Criteria**: Handles offset-ordered arbitrary nested/multi-line fluent and file-based route groups, class middleware, invokables, `singleton`/`apiSingleton`, `withRouting()`/`RouteServiceProvider`, `PATCH`/`any` verbs, namespace-qualified controller keys, merged runtime/static artisan reconciliation, and accurate resource parameter matching.

### 106. M96 — P0: Dynamic FormRequests/Rules, Exception Envelopes, Eloquent Graphs, Events/Observers & Full Config/SQL Parsing (`audit_laravel.py`)
- **Status**: `[x]` Implemented (balanced FormRequest/regex/Rule parsing, exception/config/hashing/Sanctum accuracy, Eloquent scopes/observers/events/policies, and Blueprint/SQL precision fixes)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/source-analysis/audit_laravel.py`
- **Practical Gaps Identified**:
  - Validation parser (`_normalize_php_rule_item` L93) splits regex alternation pipes (`regex:/^(a|b)$/`), drops `Rule::unique(User::class)` / `requiredIf` (inverts to `sometimes`) / `prohibitedIf` / `excludeIf` / `when` / `forEach` / `enum` / `dimensions` / custom `ValidationRule` / closure rules; dynamic `rules()` bodies bleed into `messages()`/`attributes()` via `.*?return [` fallback; misses `withValidator()`/`after()`, `prepareForValidation()`, `authorize()`, and `Validator::make($input['x'], ...)` / `$this->authorize` / `VerifyCsrfToken::$except`.
  - Exception handling (`has_custom_exception_handler` L1413) is a bare boolean (always `True` on stock Laravel 5–10 `Handler.php`)—never inspecting `render()`/`renderable`/`shouldRenderJsonWhen`/custom JSON error shapes. `inspect_data_compatibility` (L1198-1210) false-positives on `config/hashing.php` docblock comments (reporting `argon2id` on bcrypt apps) and flags Passport `HasApiTokens` as Sanctum.
  - Eloquent audit misses `$primaryKey`/`$timestamps = false`/explicit `protected $guarded = []` vs omitted `$guarded`, modular `app/Domain`/`Modules` models in `inspect_database` & `inspect_tenancy_and_connections`, nested array `$casts` (capture inline comments in `RULE_ENTRY_RE`), PHP Enum/custom Castables, `static::addGlobalScope`/`#[ScopedBy]`/`#[ObservedBy]`, `EventServiceProvider::$listen`/`$subscribe`, `AuthServiceProvider::$policies`/`#[UsePolicy]`, full relationship graphs (related model, FKs, `belongsToMany` pivots), greedy `inspect_api_resources` `toArray()`, and pollutes `morph_map_aliases` by regex-scanning the whole file when `morphMap` appears.
  - Config audit omits `config/hashing.php`, `config/session.php`, `config/cache.php`, `config/broadcasting.php`, `config/logging.php`, `config/auth.php` providers/passwords, `config/database.php` per-connection charset/collation/strict mode, `bootstrap/app.php` `withMiddleware`/`withSchedule`, schedules' `->at(...)`/weekday modifiers, Markdown mailables, `services.php`/`filesystems.php` bracket depth, and `HandleInertiaRequests::share` / Livewire Volt / Blade view composers (while `_tokenize_php_config` silently drops `===`/`&&`/`||`).
  - Migration parser corrupts `{}` boundaries across comments/strings, ignores `Schema::defaultStringLength(191)` on `string()`, emits `BIGINT` instead of `BIGINT UNSIGNED` on `foreignId`, marks `->nullable(true)` as `notnull: True`, drops `foreignIdFor` cascades, fails on nested parens & PHP 8 named args (`decimal(..., total:, places:)`), loses `change()` defaults & convention `dropForeign`/`dropIndex`, still counts dropped/renamed tables in `summary["tables"]`, ignores `DB::statement` raw DDL / `database/schema/*.sql` triggers/views/enums, and misclassifies **all** seeders containing `"seed"` in `database/seeders/` as `"reference"`.
- **Acceptance Criteria**: Comment/string-aware balanced scanning across routes, migrations, models, FormRequests, events/observers, exceptions, and all `config/*.php` + `bootstrap/app.php` policies with accurate seeder, hashing, Sanctum/Passport, and Blueprint precision/signedness resolution.

---

## Phase 17 — Customer-Identical Codegen Fidelity, Security Hardening & Async Wiring (`M97–M100`)

### 107. M97 — P0: Mass Assignment, Partial `PATCH` Semantics, Paginated Resources, Nested Ownership & Case-Insensitive Auth (`scaffold_target.py`, `security_scan.py`)
- **Status**: `[x]` Implemented (`$fillable`/`$guarded` filtering, partial `PATCH` optional DTOs + Go `r.BindInto` + Rust `Sometimes<T>`, paginated `JsonResource` mapping, query/filter/`trashed` parity, route deduplication, and `LOWER(email)` auth)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/target-adapters/scaffold_target.py`
  - `engine/target-adapters/security_scan.py`
- **Practical Gaps Identified**:
  - **CRITICAL Mass Assignment**: `_collect_model_traits` ignores `$fillable`/`$guarded`, exposing sensitive DB columns (`is_admin`, `role`, `tenant_id`, `balance`) on `Store`/`Update`.
  - **Broken Partial `PATCH` & Stale Return Bugs**: Go & Rust reuse `Store` fields/rules (`required`, non-pointer primitives), causing partial `PATCH` payloads to either fail `422` or overwrite omitted fields with zero values (`""`, `0`, `false`); Go `Update` (`L2137-2143`) and `Restore` (`L2177-2187`) return stale pre-update/pre-restore `item` structs; Rust `ValidRequest<Update{m_name}>` runs validation **before** 404 lookup (`L3023`, returning `422` instead of `404`), and Rust test gen (`L2744, L2782`) unpacks `imps: set[str]` into `is_dec` (generating `"19.90"` for `Timestamp` columns); multi-FormRequest rules overwrite each other in `_collect_rules_for_table`; Rust `Update` hardcodes `ignore = route::<Model>("id")` even for custom `route_key`.
  - **Pagination & Wrapping Parity**: Paginated `Index`/`index` returns raw paginator structs bypassing `toResourceList` / `to_resource_value` projection and Laravel `{data, links, meta}` envelopes; Go `CursorPaginate` passes `r.Page(perPage)` instead of cursor token; Rust substring-matches `my_page=`; `_collect_model_traits` stops at the first controller (`break`); `?page=` activates pagination wrongly on `->get()` endpoints; unpaginated non-Resource lists wrap in `{"<table>": items}` instead of bare `[...]`.
  - **Nested Resource IDOR & Broken Mounts**: `/customers/{customer}/orders` truncates to `/orders`, never checks parent existence (`404`), never scopes by `customer_id`, and never sets parent FK on `Store`.
  - **SoftDeletes & Case-Insensitive Emails**: Rust `index` checks `trashed_param` *before* parsing the query string (breaking `?trashed=with`), omits `?trashed=only` and `forceDelete`; `auth` queries use case-sensitive `WHERE email = ?` breaking MySQL→Postgres parity, and Rust `index` filters fail to URL-decode query params.
- **Acceptance Criteria**: Enforce `$fillable`/`$guarded` whitelist in `Store`/`Update`, distinct `Update` optional DTOs for partial `PATCH` preservation, fresh post-update/post-restore serialization, 404-before-validation parity, paginated `JsonResource` `{data, links, meta}` projection, nested parent ownership scoping, working Rust `trashed=with|only` + `forceDelete`, and `LOWER(email)` / `CITEXT` login parity.

### 108. M98 — P0: Stateful Web Sessions, CSRF Verification, Blade/Inertia (`409`)/Livewire SSR, Multi-Guard Auth & Exception Negotiation (`scaffold_target.py`)
- **Status**: `[x]` Implemented (stateful sessions/CSRF, Inertia/Blade/`409` support, Go `SanctumUserID` context propagation, multi-guard/UUID auth hardening, and `Accept` error negotiation)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/target-adapters/scaffold_target.py`
- **Practical Gaps Identified**:
  - Web/Inertia routes return `200 {"component": "..."}` JSON instead of HTML/Blade rendering or full Inertia protocol (initial HTML root view, `HandleInertiaRequests` shared props, `X-Inertia-Version` `409` + `X-Inertia-Location`, validation redirect `302` with session errors); Livewire components & `/livewire/update` have zero scaffolding; `_collect_custom_and_redirect_routes` drops root `GET /` (`L875`) and misclassifies web files containing `"api"` (e.g. `capital.php`).
  - `/sanctum/csrf-cookie` emits an unverified random `XSRF-TOKEN` cookie with no `StartSession`/`EncryptCookies` middleware and **zero CSRF token verification** on state-changing requests.
  - Auth only supports default `users` + `int64`/`i64` PKs: breaks UUID/ULID users, custom guards (`auth:admin`), `Relation::enforceMorphMap` aliases, password reset / email verification (`verified`), `argon2id` hashing/rehashing, still accepts soft-deleted users' Sanctum tokens (`L3433, 3549`), and **never injects the authenticated user ID into request context** for handlers (`auth()->user()`).
  - Non-CRUD custom routes emit `501` stubs dropping RBAC/throttle/method fidelity; errors ignore `Accept: text/html` vs `application/json` content negotiation and omit custom exception handler mappings.
- **Acceptance Criteria**: Compilable stateful session + CSRF validation middleware, Inertia/Blade rendering support + `409` reload protocol, multi-guard & UUID/ULID user context propagation in Go & Rust (rejecting soft-deleted accounts), `argon2id` hash parity, root `/` & web method parity, and `Accept` error negotiation.

### 109. M99 — P0: Encrypted Casts, `$with`/`$appends`/Observers/Events/Mail/Notifications, S3 & Symlink-Safe Storage (`scaffold_target.py`)
- **Status**: `[x]` Implemented (`evalSymlinks`/`canonicalize` symlink-safe storage, encrypted cast/pointer JSON support, expanded schedule wiring, and Rust schema/type parity without `mod.rs` collisions)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/target-adapters/scaffold_target.py`
- **Practical Gaps Identified**:
  - Model `encrypted` casts leak raw Laravel ciphertext JSON `{iv,value,mac,tag}` on read and store plaintext on write (`DecryptLaravelPayload` is an unwired orphan); Go `json.RawMessage` is non-pointer (`Store`/`Update` zero/nil corruption); `$with` eager-loaded relations, `$appends` computed properties, `date:Y-m-d` timezone formatting, and PHP enums are omitted from responses.
  - `Mailables`, `Notifications`, `Events`/`Listeners`, `Eloquent Observers`, and `Broadcast Channels` have **zero code generated**; Go/Rust `commands`, `jobs`, `policies`, and `schedule` helpers are unreferenced stubs without wiring into `bootstrap/app.go` / `src/app.rs` (`cron(...)` / `dailyAt(...)` collapse to `.Hourly()`, and Rust lacks `everyFiveMinutes`).
  - Rust migrations emit files with no `mod.rs` / `src/app.rs` registration and drop `float`/`double`/`jsonb`/`date`/`time`/`fulltext`/`spatial`; Go extended framework tables emit unused `"go.laravel.com/db"` imports (`L1581-1587`).
  - Storage handlers omit symlink escape canonicalization (`EvalSymlinks`/`canonicalize`), reject valid `a..b.txt` filenames (`L4602`), omit `multipart/form-data` uploads, never wire `DownloadPublic`/`VerifySignedURL` `signed` middleware, and lack S3/presigned URL or `StreamDownload` support.
- **Acceptance Criteria**: Transparent Laravel `APP_KEY` encrypt/decrypt on encrypted model columns, pointer-safe JSON updates, `$with`/`$appends`/enum serialization, `filepath.EvalSymlinks`/`fs::canonicalize` symlink-safe storage + `signed` route middleware + multipart upload & S3 helpers, complete Rust migration/type/index parity, and full app wiring of commands/jobs/observers/mail/events/schedules.

### 110. M100 — P1: Proxy-Safe Redis Rate Limiting, `405 Method Not Allowed`, Expanded Security Gate & Registry Accuracy (`scaffold_target.py`, `security_scan.py`, `target_registry.py`)
- **Status**: `[x]` Implemented (`TRUSTED_PROXIES`-aware throttling without shared Rust global buckets, Spatie `model_type` scoping, fixed `security_scan.py --workspace` CLI forwarding, multiline SQLi/CORS checks, and additive profile security rules)
- **Priority**: P1 (High)
- **Target Files**:
  - `engine/target-adapters/scaffold_target.py`
  - `engine/target-adapters/security_scan.py`
  - `engine/target-adapters/adapter.py`
  - `engine/target-adapters/target_registry.py`
- **Practical Gaps Identified**:
  - Rate limiter trusts spoofable client `X-Forwarded-For` directly, falls back to a shared `"global"` bucket in Rust when absent, uses unbounded in-memory maps (DoS / not multi-instance Redis-backed), and drops secondary `throttle:` / `RateLimiter::for(...)` named limiters & `X-RateLimit-Reset`.
  - RBAC Spatie queries omit `model_type` (cross-model ID collision), `model_has_permissions`, and `Gate::before`; policy stubs always `return true`; multi-tenancy lets unauthenticated clients query all rows when `X-Tenant-ID` is omitted or switch tenants via header spoofing.
  - Unsupported HTTP verbs on valid paths return `404` instead of `405` + `Allow` header.
  - `security_scan.py` parses `--workspace` CLI flag without passing it to `scan_target()` (`L196-204`), misses dynamic Origin reflection CORS (`Origin` echo + `Allow-Credentials: true`), mass assignment gaps, symlink escapes, unverified `X-Tenant-ID`, `WhereRaw`/`OrderByRaw`/`laravel::db::raw!(format!(...))` SQL injection, and extra secret names (`WEBHOOK_SECRET`, `AWS_SECRET_ACCESS_KEY`, `REDIS_PASSWORD`); `target_registry.py` omits `middleware/`, `helpers/`, `policies/`, `commands/`, `jobs/` from `layout_globs` and runs `gofmt -l .` into `vendor/`.
- **Acceptance Criteria**: `TrustProxies`-aware, bounded/Redis-backed rate limiting, `405 Method Not Allowed` with `Allow` header, Spatie `model_type` + authenticated tenant resolution, fixed `security_scan.py --workspace` CLI + expanded blocking rules, and accurate `target_registry` globs/gates.

---

## Phase 18 — Cross-Engine Database Translation, Bulk ETL & Production Cutover (`M101–M102`)

### 111. M101 — P0: Complete MySQL→PostgreSQL Schema/Collation Translator, Robust DDL Parser & Chunked ETL Copier (`compare_database.py`, `scripts/snapshot-database.sh`)
- **Status**: `[x]` Implemented (MySQL->Postgres type/collation/`ENUM`/zero-date translation, comment/escape-safe DDL parser, partition exclusion, TLS/legacy MySQL catalog fallback, `IS NOT NULL` `setval`, and `etl_sync_tables`/`etl-sync`)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/database-comparator/compare_database.py`
  - `scripts/snapshot-database.sh`
  - `scripts/compare-database.py`
- **Practical Gaps Identified**:
  - `_normalize_sql_type` & `_map_canonical_type_to_postgres` emit invalid Postgres DDL (`INTEGER(11)` for `INT(11)`, `DEFAULT 0/1` for `BOOLEAN`, unmapped `TINYINT(1) UNSIGNED`, `ENUM`, `SET`, `YEAR`, `MEDIUMTEXT`/`LONGTEXT`, `MEDIUMBLOB`/`LONGBLOB`, `VARBINARY`, unscaled `NUMERIC` from `POSTGRES_CATALOG_SQL`), force naive MySQL `DATETIME` to `TIMESTAMPTZ`, omit `*_ci` collation -> `CITEXT`/`LOWER()` index translation, miss `0000-00-00` zero-date & `\x00` UTF-8 NUL sanitization, and omit MySQL `EXTRA` `auto_increment` / generated-column expressions / PG `EXCLUDE` & partition metadata (plus `UPPER(COLUMN_TYPE)` uppercases MySQL `enum('active')`, `MYSQL_CATALOG_SQL` breaks on MySQL 5.7, `POSTGRES_CATALOG_SQL` joins `tc`/`kcu` without `table_name` and collides triggers/routines across tables/overloads).
  - `generate_postgres_sequence_sync_sql` (L2330-2369) looks up `schema.get("tables")` instead of canonical top-level table maps, checks `auto_increment` vs `autoincrement`, matches `"INT" in "POINT"/"INTERVAL"`, and breaks on schema-qualified names.
  - `parse_sql_ddl_schema` discards `/*!...*/` MySQL conditional DDL while choking on `--`/`/* */` comments, `\'` escapes, dollar-quoting, `DECIMAL(10,2) UNSIGNED`, expression indexes (`lower(email)`), multi-statement trigger/view/procedure bodies, and `pg_dump` `ALTER COLUMN ... SET DEFAULT nextval(...)`; `_normalize_default` corrupts `'a::b'::text`.
  - **Zero bulk ETL / dual-write backfill tool**: Snapshots materialize entire tables in RAM (MySQL `JSON_OBJECT` also crashes on `BLOB` columns, loses `DECIMAL` precision via IEEE floats, hits `ARG_MAX`, and forces `--ssl-mode=DISABLED`); `_StreamSession` can deadlock on >64KB `stderr`, and `stream_compare_tables` permanently desynchronizes cursors on missing/extra rows, rejects `schema.table`, requires PKs, and lacks CLI flags.
- **Acceptance Criteria**: Valid Postgres DDL generation across all MySQL/MariaDB types/collations/`ENUM` (preserving literal case)/`UNSIGNED`/checks/indexes, schema-aware sequence sync SQL, hardened SQL dump parser, chunked MySQL→Postgres ETL copier (with TLS & binary/decimal parity) + cursor-safe PK-less stream verification.

### 112. M102 — P0: Runtime Asset Packaging, Strangler-Fig Canary Gateway, Real Probes/SIGTERM Drain & Rollback Rehearsal (`generator.py`, `scaffold_target.py`)
- **Status**: `[x]` Implemented (`geo`-gated strangler-fig gateway mount + `--auto-rollback` switcher, coexistence `php -S` + healthchecks, Go `runtime_dirs` packaging, non-root systemd, safe `TRUSTED_PROXIES` defaults, and `/livez`/`/readyz` probes)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/deployment-generator/generator.py`
  - `engine/target-adapters/scaffold_target.py`
- **Practical Gaps Identified**:
  - Go Dockerfile (`generator.py:170-200`) omits `runtime_dirs` (`resources`, `database`, `config`, `public`); Rust Dockerfile lacks `tzdata` and workspace/SQLx support; neither includes `HEALTHCHECK`; Compose/coexistence omits worker/scheduler cron coordination (`schedule:work` vs `schedule:run`), DB healthchecks, and uses weak default credentials / broken `php-cli` service.
  - Env contradictions: `generator.py` emits `WEBHOOK_SIGNING_SECRET` & `schedule:work` (Compose) vs `scaffold_target.py` reading `WEBHOOK_SECRET` & `verify` checking `schedule:run`; omits `SESSION_*`, `CACHE_STORE`, `QUEUE_CONNECTION`, `REDIS_PREFIX`, `APP_CIPHER`, `APP_PREVIOUS_KEYS`, `SANCTUM_STATEFUL_DOMAINS`; defaults `TRUSTED_PROXIES=*`.
  - **Gateway Nginx blockers**: `_render_gateway_nginx_conf` L569 emits invalid Nginx `return 200` syntax (fails `nginx -t`), lacks `proxy_next_upstream off` (risking duplicate non-idempotent `POST` retries), lacks Docker DNS `resolver`/timeouts, allows untrusted external `X-Backend-Target` override header, flips all traffic globally (no strangler-fig canary splitting), and `switch-backend.sh` uses `mv -f` which breaks the single-file Docker bind-mount inode in `docker-compose.coexistence.yml` and omits post-flip healthchecks + container reload.
  - `systemd` unit runs as `root` without sandboxing or worker/scheduler units; `verify_deployment_runtime` lacks `/readyz` vs `/livez` and in-flight request/worker `SIGTERM` drain testing (`compose down` exit `0` passes even on `SIGKILL`!); coexistence probes skip Redis prefix/PHP-`serialize()` compatibility; `verify_cutover_rehearsal` defaults `sequence_check_passed=True`/`backup_verified=True` & coexistence skips UUID monotonicity (`id is None`); `scripts/snapshot-database.sh` runs schema-only non-atomic dumps; rollback rehearsal lacks automated switch/DB-restore/reverse-sync execution.
- **Acceptance Criteria**: Valid `nginx -t` gateway with strangler-fig route/canary splitting + inode-safe switch + `proxy_next_upstream off` + auto-revert healthchecks, complete Go+Rust Docker assets + `tzdata` + healthchecks, aligned env contracts with safe `TRUSTED_PROXIES`, non-root hardened systemd units, Redis/session compatibility probes, and live in-flight `SIGTERM` drain tests.

---

## Phase 19 — High-Fidelity Capture, Mocking, Browser/WS & Performance Parity (`M103–M104`)

### 113. M103 — P0: Unified Replay Engine, Multipart Arrays, Cookie/Cache/`304`/Error Parity & Live Mailpit/Queue Side-Effect Diffing (`contracts.py`, `capture.py`, `runner.py`, `parity_report.py`)
- **Status**: `[x]` Implemented (multipart array/multi-file/RFC quoting, `doseq=True` forms + raw bodies, wildcard `field_policies` protected from volatile stripping, multi-resource `generate_three_way_spec_from_audit` with PATCH/`[200,204]`, `Content-Type`/`204`/connection-error checks)
- **Priority**: P0 (Critical)
- **Target Files**:
  - `engine/contract-store/contracts.py`
  - `engine/behaviour-capture/capture.py`
  - `engine/differential-runner/runner.py`
  - `engine/reporting/parity_report.py`
- **Practical Gaps Identified**:
  - `compare_three_way_runtimes` bypasses `evaluate_response` (losing `204` empty-body, headers, cookies, downloads, pagination, `sorted_by`, side effects), drops `multipart_files`/`form_body`/`query`/`hmac`, sends broken `"body"` key ignored by `HttpSessionClient.execute` (while `form_body` `urlencode` omits `doseq=True`), mixes `{var}` vs `{{var}}`, uses shared `CookieJar`/`handoff_vars.setdefault`, crashes on `URLError`, and mutates shared DB across backends without reset/isolation. `shadow_replay` leaks cookies via shared clients and drops HTML/cookie/download/raw-body checks.
  - `HttpRequestSpec` & `_encode_multipart` omit RFC 5987 escaping, multi-value `tags[]`/`attachments[]`, and streaming uploads.
  - `parse_set_cookie_attributes` ignores `Max-Age`, `Expires`, `Path`, `Domain`, `Partitioned` and overwrites multi-cookie headers; `evaluate_response` ignores unexpected extra `Set-Cookie` headers and unexpected validation keys; `tracked_headers` omits `ETag`, `Last-Modified`, `Vary`, `Allow`, `X-RateLimit-Remaining`, and `304 Not Modified` conditional requests.
  - `generate_three_way_spec_from_audit` has early `break` (only 1 table), breaks on nested `{parent}/{tbl}`, skips authenticated CRUD/404/422, skips `PUT`/`PATCH` partial preservation, and omits pagination/filter/sort/search/403/405/429 scenarios. `_strip_volatile` deletes keys *before* `field_policies` runs, and wildcard array policies (`$.data[*].field`) fail in `_diff_laravel_values`.
  - `_extract_side_effects` reads only synthetic debug headers—no Mailpit/SMTP message snapshot/diff or DB `jobs`/`failed_jobs`/`notifications` table/Redis queue diffing during replay.
  - `compatibility-ledger.json` (`parity_report.py:142-168`) fails to match parameterized audit routes (`/orders/{id}`) against concrete replay paths (`/orders/42`), and `_compute_test_translation_coverage` ignores `#[laravel::test]` in Rust.
- **Acceptance Criteria**: Route `compare_three_way_runtimes` through unified `evaluate_response`, support raw `body` + multipart array/RFC-5987 uploads + DB isolation per target, apply `field_policies` + wildcards before volatile stripping, validate full `Set-Cookie`/`Cache-Control`/`ETag`/`304`/`405`/`429`/`500` envelopes, compare Mailpit/DB queue side effects automatically, expand multi-resource + partial `PATCH` + query-param 3-way synthesis, and normalize route templates in `parity_report.py` + recognize `#[laravel::test]`.

### 114. M104 — P1: SSE/Streaming, WebSocket/Broadcasting Auth, Outbound HTTP VCR Mocking, Headless Browser/Livewire/Inertia `409` & p95/N+1 Parity (`contracts.py`, `capture.py`, `runner.py`)
- **Status**: `[x]` Implemented (bounded SSE reader & RFC event parser, timestamped Stripe/Slack/Svix HMAC schemes, Inertia `409 X-Inertia-Location`, RFC 6455 WebSocket upgrade verifier, Livewire snapshot parity, outbound VCR parity, and p95/N+1 budget gates)
- **Priority**: P1 (High)
- **Target Files**:
  - `engine/contract-store/contracts.py`
  - `engine/behaviour-capture/capture.py`
  - `engine/differential-runner/runner.py`
- **Practical Gaps Identified**:
  - `HttpSessionClient.execute` calls blocking `resp.read()`, hanging open SSE streams; `verify_streaming_inertia_proxy_parity` ignores `event:`/`id:`/`retry:`/JSON `data:` diffing/TTFE.
  - `/broadcasting/auth` synthesis omits auth workflows, presence `channel_data`, and Pusher/Reverb HMAC signature checks; zero WebSocket (`ws://`) subscription or event broadcast parity exists.
  - No outbound third-party HTTP mock/VCR server or timestamped Stripe/Slack webhook signature generation during capture/replay (risking live external calls or non-deterministic third-party failures).
  - No headless browser (Playwright) runner for JS SPAs/Blade/CORS/CSPs; Inertia checks omit `X-Inertia-Version` `409` hard reloads, partial reloads, and validation redirects; Livewire `/livewire/update` is untested.
  - Zero p95 multi-sample latency parity or SQL N+1 query-count instrumentation across PHP, Go, and Rust.
- **Acceptance Criteria**: Non-blocking SSE parser & contract integration, authenticated `/broadcasting/auth` + WebSocket Pusher/Reverb event parity, local outbound HTTP VCR mock proxy + timestamped Stripe/Slack HMAC helpers, headless browser + Inertia `409`/Livewire checks, and multi-sample p95 + SQL query-count regression gates.
