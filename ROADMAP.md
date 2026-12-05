# Laravel Migrate — Implementation Roadmap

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
- **Status**: `[x]` Completed — validated against real `laravel new --go` (`go.laravel.com v0.2.0`) and `laravel new --rust` (`laravel-rust 0.2`) outputs (`Laravel CLI 0.4.0`), fixed `go.laravel.com` detection, clean command extraction, `upgrading` skill mapping, and `os.walk` pruning in `check_php_independence`.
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
- **Status**: `[x]` Completed — added `parse_sql_ddl_schema` (PostgreSQL `pg_dump` & MySQL `mysqldump`), `snapshot_postgres`, `snapshot_mysql`, `parse-ddl` CLI, and `--output` support on `compare-schemas` / `compare-deltas`.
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
- **Status**: `[x]` Completed — added grouped/prefixed/middleware route parsing, `Route::resource` / `apiResource` expansion, FormRequest rules, Policy abilities, Eloquent model details, and optional read-only `--run-artisan` (`php artisan route:list --json`) with clean static fallback.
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
- **Status**: `[x]` Completed — added shared `HttpSessionClient` with `CookieJar` + template variable extraction (`json:`/`header:`/`cookie:`), `workflow` contracts, `X-Dispatched-Jobs`/`_meta` side-effect parity checks, and `cli` capture & replay parity.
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
- **Status**: `[x]` Completed — added `--output` flags to `adapter.py run-gates` and `generator.py verify`, added `compare-all` in `compare_database.py`, added `--update-state` reconciliation in `parity_report.py`, and updated `skills/verify/SKILL.md`.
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
- **Status**: `[x]` Completed — added `scripts/resolve-engine.sh`, standalone `LARAVEL_MIGRATE_ROOT` fallback instructions in all 4 `SKILL.md` files, and `skills.sh` documentation in `README.md`.
- **Priority**: Medium
- **Target Files**:
  - `skills/{audit,plan,migrate,verify}/SKILL.md`
  - `scripts/` / `README.md`
- **Scope**:
  - Ensure skills installed standalone via `npx skills add devravik/laravel-migration` gracefully locate or bootstrap the `laravel-migrate` engine/scripts if `<plugin-root>/engine` is not adjacent to the copied `SKILL.md` directory.
  - Document both plugin installation and `npx skills add` workflow clearly.
- **Acceptance Criteria**:
  - Skills provide deterministic fallback instructions when invoked outside a full plugin directory.

### 7. GitHub Actions CI & Remote Release
- **Status**: `[x]` Completed — added `.github/workflows/ci.yml` (`bash -n` + `unittest`), pushed `main` to `origin`, and verified `npx skills add devravik/laravel-migration --list`.
- **Priority**: Medium
- **Target Files**:
  - `.github/workflows/ci.yml`
  - `README.md`
- **Scope**:
  - Add CI workflow running `python3 -m unittest discover -s tests -p "test_*.py" -v`, JSON/TOML validation, and shell script syntax checks (`bash -n`).
  - Push local commits (`main`) to `git@github.com:devravik/laravel-migration.git` and verify public `skills.sh` discovery (`npx skills add devravik/laravel-migration --list`).
- **Acceptance Criteria**:
  - CI passes on `main`, and `skills.sh` / `npx skills add` resolves all skills cleanly.

### 8. Static Security & Pragmatic SOLID Target Scanner + Hermes Plugin Wrapper
- **Status**: `[x]` Completed — added `engine/target-adapters/security_scan.py` (wired into `skills/verify/SKILL.md`), Hermes native plugin wrapper (`hermes/plugin.yaml`, `hermes/__init__.py`, `scripts/install-agents.sh`), and unit tests.
- **Status**: `[x]` Completed — added `engine/target-adapters/security_scan.py` (wired into `skills/verify/SKILL.md`) and optional Hermes native plugin wrapper (`hermes/plugin.yaml`, `hermes/__init__.py`, wired into `scripts/install-agents.sh`).
- **Priority**: Low
- **Target Files**:
  - `engine/target-adapters/security_scan.py` (new)
  - `plugin.yaml` / `__init__.py` (optional Hermes native plugin wrapper)
- **Scope**:
  - Deterministic target code scanner flagging raw SQL string interpolation, unparameterized queries, hardcoded secrets, or routes missing auth/policy middleware.
  - Optional Hermes native Python plugin wrapper (`plugin.yaml` + `register(ctx)`) if direct runtime tool hooks are desired beyond `AGENTS.md` + `SKILL.md`.
- **Acceptance Criteria**:
  - Scanner catches sample Go/Rust security anti-patterns in unit tests with zero false positives on clean parameterized code.
