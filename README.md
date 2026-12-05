<div align="center">

<img src="assets/banner.webp" alt="Laravel Migrate - PHP to Rust and Go" width="680" />

# Laravel Migrate

**Local, agent-driven migration toolkit for porting existing Laravel PHP applications to native Laravel Go or Laravel Rust with deterministic analysis, gated planning, and multi-layer verification.**

[![CI](https://github.com/devravik/laravel-migrate/actions/workflows/ci.yml/badge.svg)](https://github.com/devravik/laravel-migrate/actions/workflows/ci.yml)
[![skills.sh](https://img.shields.io/badge/skills.sh-npx%20skills%20add-black?logo=npm)](https://skills.sh/)
[![Agents](https://img.shields.io/badge/Agents-Claude%20Code%20%7C%20Antigravity%20%7C%20Gemini%20%7C%20Hermes%20%7C%20Codex%20%7C%20Cursor-blue)](#install-on-any-coding-agent)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[**Quick Start**](#quick-start) · [**Why Laravel Migrate**](#why-not-naive-ai-rewrites) · [**Workflow**](#the-4-step-workflow) · [**Capabilities**](#implemented-toolkit-capabilities) · [**Supported Agents**](#install-on-any-coding-agent) · [**Safety Gates**](#non-negotiable-safety-guardrails)

</div>

---

## Why Not Naive AI Rewrites?

Asking an AI coding assistant to *"rewrite my Laravel app in Go or Rust"* looks fast for the first hour-and breaks silently in production:

| Risk | Naive AI Translation | With **Laravel Migrate** |
| :--- | :--- | :--- |
| **Framework APIs** | Guesses outdated Go/Rust syntax from training memory | Bootstraps live **Framework Intelligence** (`AGENTS.md`, `.agents/skills/`, exact version) from your initialized target before coding |
| **Database Continuity** | Renames tables/columns, drops decimals, breaks next migration | Parses chronological PHP migrations, preserves schema/keys/precision/defaults/indexes, flags unsupported DDL (`procedures`/`extensions`) as `unverified`, and reconciles `migrations` table rows |
| **Hidden Data Formats** | Breaks `App\Models\*` morph types, `Crypt` columns, `$2y$` / Sanctum | Audits polymorphic `*_type` discriminators, `encrypted` casts, signed URLs, `SoftDeletes`, and PHP `serialize()` surfaces |
| **Subsystems** | Only translates HTTP routes; forgets schedulers & webhooks | Audits & plans Console commands, schedulers, mails, notifications, queues, RBAC gates/policies, HMAC webhooks, broadcasting & S3 |
| **Third-Party Packages** | Quietly swaps or stubs out Composer packages mid-build | Suggests verified Go/Rust crates/modules + live registry versions (`proxy.golang.org` / `crates.io`) & fallbacks **before** coding |
| **Scope Drift** | AI makes unapproved architectural/package changes silently | Hard **approval & scope-change gates** block target writes if `plan.json` drifts or new packages/features lack user confirmation |
| **Workflow Auditability** | *"It compiles"* with subtle JSON `null` vs `[]` or float bugs | Replays HTTP, workflow, HMAC & CLI contracts, reconciles applied `migrations` + batches, and emits a **Migration Compatibility Ledger** with explicit evidence tiers |

---

## Quick Start

### 1. Install the Skills & Plugin

```bash
# Universal install via skills.sh (Claude Code, Cursor, Codex, OpenCode, etc.)
npx skills add devravik/laravel-migrate
```

<details>
<summary>Or install natively for Claude Code, Antigravity, Gemini CLI, Hermes, or Codex</summary>

```bash
# Claude Code
claude plugin install /path/to/laravel-migrate
# Or load directly for one session
claude --plugin-dir /path/to/laravel-migrate

# Antigravity (AGY)
agy plugin install /path/to/laravel-migrate

# Gemini CLI
gemini extensions install /path/to/laravel-migrate

# Hermes Agent / OpenAI Codex / Cursor / OpenCode
./scripts/install-agents.sh --agent hermes   # or codex / cursor / opencode
```

> **Standalone `skills.sh` note:** Skills automatically locate the deterministic Python engine via `$LARAVEL_MIGRATE_ROOT` or clone it to `~/.local/share/laravel-migrate` when invoked outside a full plugin directory.

</details>

### 2. Run in Your Workspace Root

Open your AI coding agent in the parent workspace folder containing your Laravel PHP app (`my-app/`). *Discovery scans the workspace root and immediate child directories (`my-app/`, `my-app-go/`, `my-app-rust/`), flagging ambiguity rather than guessing.* Then follow the four gated commands:

```text
1. /laravel-migrate:audit                     # Read-only PHP source, DB timeline, crypto & package audit
2. /laravel-migrate:plan --target=go          # or --target=rust (inspects target SDK, generates plan & awaits sign-off)
3. /laravel-migrate:migrate --target=go       # Builds target-native vertical slices cleanly after approval
4. /laravel-migrate:verify                    # Replays contracts, DB parity, security scan & cutover checks
```

---

## The 4-Step Workflow

```mermaid
flowchart LR
    A["1. Audit (Read-Only)<br/>audit_laravel.py + package_advisor.py"] --> B["2. Plan & Developer Sign-Off<br/>Framework Intel + planner.py + approve-plan"]
    B --> C["3. Incremental Native Migrate<br/>Go/Rust Skills + safety-guard.py"]
    C --> D["4. Verify & Cutover Gate<br/>HTTP/CLI Replay + DB & Applied Migrations + Security"]
```

| Stage | Skill | What Happens | Saved Artifacts (`.laravel-migrate/`) |
| :--- | :--- | :--- | :--- |
| **Audit** | `audit` | Inventories routes, FormRequests, models, chronological migrations, subsystems, third-party packages + live Go/Rust versions, frontend stack (Inertia/Livewire/Blade/Vite), and data/crypto hazards-without touching PHP files. | `state.json`, `source-fingerprint.json`, `audit/{inventory,packages,package-recommendations,database}.json`, `audit/audit-report.md` |
| **Plan** | `plan` | Verifies or initializes sibling `*-go` / `*-rust` app, reads its live `AGENTS.md` + `.agents/skills/`, builds a dependency-ordered backlog starting with historical `database_migrations`, and requires explicit developer sign-off (`approve-plan`). | `framework-intelligence/{go,rust}/`, `contracts/`, `plans/{go,rust}/{plan.json,migration-plan.md}` |
| **Migrate** | `migrate` | Implements vertical slices following target framework skills and Pragmatic SOLID. Lifecycle hooks halt target edits if any unapproved package, feature, or schema deviation is needed (`propose-scope-change`). | Native target code + tests, updated `state.json` checkpoints |
| **Verify** | `verify` | Runs native build/fmt/lint/tests, static security scan (raw SQL, hardcoded secrets, non-constant-time webhook HMACs, tenant filters), PHP-independence check, differential HTTP/CLI replay (explicit per-field normalization policies + evidence tiers), strict schema + row-delta + applied `migrations` + batch checks, Compatibility Ledger generation, and target-aware deployment verification. | `verification/{native-gates,security-scan,differential-results,database-parity,migration-history,applied-migrations,deployment-check}.json`, `reports/{compatibility-ledger,parity-report}.{json,md}` |

---

## Implemented Toolkit Capabilities

Structured analysis, planning, safety enforcement, and verification components wired directly to deterministic Python CLI modules (`64` automated unit, integration, live Postgres/Docker, live Composer Laravel/PHP interop, and real-toolchain E2E tests across 4 CI jobs):

- **Deep PHP Subsystem Extraction & Route Coverage**
  - Scans `routes/**/*.php` recursively (plus nested route folders, grouped/prefixed/middleware routes, `Route::resource` / `apiResource`, and optional `--run-artisan` live `route:list`/`about`/`schedule:list`/`event:list`/`composer show` reconciliation tagging `discovered_from_source` vs `registered_at_runtime` vs `not_resolved`), FormRequest rules, Policies, Gates (`Gate::define`, `Gate::before`), Spatie RBAC (`HasRoles`), Artisan commands, scheduled tasks, Mailables, Notifications, Blade views, Observers, Event-Listener bindings, queues, Broadcast channels, Flysystem/S3 disks, and external payment/email/SMS/OAuth integration sandbox metadata.
- **Database History, Native Catalog Introspection & `migrations` Continuity**
  - Reconstructs exact cumulative DDL history (`create`, `table`, `drop`, `rename`, `morphs`, `softDeletes`, constraints, FKs) into `effective_schema`.
  - Compares tables (failing on unapproved `extra_tables`), columns, types, nullability, PKs, column `default` values, `indexes`/uniqueness (including partial `WHERE` predicates & expression indexes), composite/single foreign keys with `ON DELETE`/`ON UPDATE` actions, sequences, `check_constraints`, views, triggers, BLOB payloads, and strict column-by-column row deltas (`DEFAULT_VOLATILE_COLS = ()`, with explicit `--column-policies` blocking unapproved `ignored`/`tolerance`/`deterministic` on PK/FK/tenant/financial/security columns, using `Decimal` tolerances, enforcing bounded `fullmatch` + 1-to-1 bijection on `deterministic`, recording `suppressed_mismatches_count`/`affected_row_count`, and multiset matching on PK-less tables) across **SQLite**, **PostgreSQL** (`generate_postgres_ddl_from_effective_schema` with deferred circular FKs + single-transaction `REPEATABLE READ` `pg_catalog` snapshot), and **MySQL** (explicitly marking separate-transaction catalog vs row reads). Tracks `catalog_inspection` method/completeness explicitly (`fallback`/`partial` never becomes `verified`) and flags unsupported DDL objects (`procedures`, `extensions`, etc.) as `unverified`.
  - Verifies historical migration ordering (`compare-migrations`) and reconciles applied `migrations` rows including unexpected extra rows and `batch` parity (`compare-applied-migrations`).
- **Third-Party Package Advisor & Informed Approval Gate**
  - Maps Composer dependencies to Go/Rust replacements, optionally queries **`proxy.golang.org` & `crates.io`** for latest versions (`--check-versions`), and emits concrete fallback strategies (custom native build, ecosystem library, sidecar service, or defer) when no 1:1 equivalent exists.
  - Enforces explicit plan + package sign-off (`approve-plan`) and out-of-plan confirmation (`propose-scope-change --confirm`) via hook enforcement.
- **Data-Format, Crypto, Multi-Tenancy & API Serialization Awareness**
  - Audits polymorphic `*_type` FQCN risks vs `Relation::enforceMorphMap`, `encrypted` model casts & `Crypt`, `$2y$` bcrypt / Argon2id / Sanctum / Passport tokens, signed URLs (`URL::temporarySignedRoute`), `SoftDeletes`, PHP `serialize()` queue/session surfaces, Inertia/Livewire/Vite protocols, `RateLimiter::for`, reference seeders, `lang/`, `DB::raw` / trigger / view hazards, Eloquent API Resources (`JsonResource` / `whenLoaded`), model `$hidden`/`$appends`/`$with`, `HasUuids`/`HasUlids`, multi-DB read/write splits, and multi-tenancy scoping (`tenant_scope_missing`).
- **Artifact-Backed Differential Parity, Compatibility Ledger & Deployment Gates**
  - Enforces explicit per-field normalization policies (`exact`, `deterministic`, `format`, `ignored` with documented `reason`) instead of silently skipping `id`, `token`, or timestamps.
  - Catches subtle Go/Rust regressions: `null` slices vs `[]`, decimal string scale truncation (`"19.90"` vs `19.9`), missing `Content-Type` headers, download byte-length mismatches, `422` `{message, errors}` validation envelopes, pagination envelopes, CORS / `Cache-Control` / rate-limit headers, `Set-Cookie` flags (`HttpOnly`, `SameSite`, `Secure`), multipart uploads, binary/CSV downloads, and `/broadcasting/auth`.
  - Enforces 10 mandatory gates (`native_gates`, `security_scan`, `differential_contracts`, `database_parity`, `migration_history`, `applied_migrations`, `state_compatibility`, `compatibility_ledger`, `deployment_readiness`, `source_drift`), requires all required contracts with explicit execution `evidence_tier` to pass, enforces complete dependency graphs (`depends_on`, cycles, `required_database_objects`, `required_state_boundaries`), separates `static_ready` from `runtime_verified`, and outputs a unified **Migration Compatibility Ledger** (`compatibility-ledger.json`) linking routes, tables, jobs, schedules, contracts, target handlers/tests, and evidence tiers.
  - Enforces first-class `state_compatibility` boundaries (`database_records`, `sessions_and_auth`, `queues_and_events`, `crypt_encrypted_fields`, `cache_and_redis`, `files_and_object_storage`, `external_integrations`) resolved via PHP expression parsing (`.env` + `config/*.php` defaults + 5-tier config provenance + explicit `unsupported_expression` tracking) across audit -> dependency-aware plan -> `.laravel-migrate/verification/`-contained schema-v1 probes (`run-state-probe` parsing real test runner assertions under timeout/process-group/secret-scrubbed guards, `import-evidence` preserving original CI provenance & fingerprints, `verify-state` enforcing strategy-aware `ROLLBACK_CONTRACTS` and complete `.issubset()` boundary checks) -> parity gating.
  - Supports read-only `shadow-replay`, 1:1 PHPUnit/Pest -> Go/Rust test-case coverage tracking, `tested_coverage` reporting, `crates.io` license/yanked inspection, bidirectional `Crypt` AES-CBC/GCM + `APP_PREVIOUS_KEYS` rotation / signed-URL / PHP `serialize()` probes (validated against live Composer-installed Laravel `Encrypter`/`UrlGenerator`/`Hash`), sequence continuity checks (`check_sequence_continuity`), cross-tenant negative IDOR & worker soak probes, expand-contract cutover rehearsal (`verify_cutover_rehearsal`), 6-archetype corpus validation, `.dockerignore` + lockfile-aware Docker/CI generation (conditional Redis/worker Compose services), `verify --verify-runtime` distinguishing `binary_start_verified` from `container_start_verified` and `compose_config_verified`/`compose_services_verified` vs `compose_stack_start_verified` with strict per-check statuses, decompressed layer secret inspection, and active-request `SIGTERM` shutdown verification, `systemd`, `rollback.md`, and `cutover-checklist.md`.

---

## Non-Negotiable Safety Guardrails & Boundaries

Enforced at the workflow hook layer by [safety-guard.py](hooks/scripts/safety-guard.py) across Claude Code (`hooks/hooks.json`) and Antigravity (`hooks.json`):

> **Scope note:** `safety-guard.py` provides fail-closed workflow hook enforcement for supported agent runtimes—not OS-level container/filesystem isolation. Always run target builds and parity tests against isolated clones or containers rather than production hosts.

1. **Source PHP Directory is Protected** - File-edit tools (`write_file`/`edit_file`) and common shell writers (`>`, `tee`, `sed -i`, `perl -pi`, `cp`, `mv`, `rm`, `dd`, `find -exec`, `xargs`, `git apply`, inline Python/PHP writers, resolved across symlinks) targeting the PHP app are blocked.
2. **Plan Sign-Off Lock** - Writes inside Go/Rust target directories are blocked until `approve-plan` succeeds (and blocked again if `plan.json` SHA-256 changes after approval). Source fingerprinting also tracks `resources/`, `public/`, `bootstrap/`, `lang/`, `tests/`, `.env.example`, and `package.json` alongside `app/`, `routes/`, `config/`, and `database/migrations/`.
3. **Out-of-Plan Scope Lock** - Discovering an unapproved package, feature, or schema change pauses target writes until the developer is informed and confirms (`propose-scope-change --confirm`).
4. **Production Database Protection** - Destructive and production-targeted database commands (`migrate:fresh`, `migrate:reset`, `db:wipe`, `DROP DATABASE`, `TRUNCATE`, `APP_ENV=production` mutations) are blocked; parity checks require isolated database clones.
5. **Fail-Closed Validation & Honest Reporting** - Malformed hook payloads fail closed, and every gate reports strictly as `verified`, `partially_verified`, `unverified`, `blocked`, or `failed` with explicit `evidence_tiers` and per-feature `framework_evidence`.

---

## Install on Any Coding Agent

| Runtime | Discovery & Hooks | Setup |
| :--- | :--- | :--- |
| **`skills.sh` CLI** | `skills/{audit,plan,migrate,verify}/SKILL.md` | `npx skills add devravik/laravel-migrate` |
| **Claude Code** | `.claude-plugin/plugin.json`, `skills/`, `agents/`, `hooks/hooks.json` | `claude plugin install /path/to/laravel-migrate` |
| **Antigravity (AGY)** | `plugin.json`, `skills/`, `agents/`, `rules/AGENTS.md`, `hooks.json` | `agy plugin install /path/to/laravel-migrate` |
| **Gemini CLI** | `gemini-extension.json`, `GEMINI.md`, `skills/`, `commands/` | `gemini extensions install /path/to/laravel-migrate` |
| **Hermes Agent** | `hermes/plugin.yaml`, `hermes/__init__.py`, `AGENTS.md`, `.agents/skills` | `./scripts/install-agents.sh --agent hermes` |
| **Codex / Cursor / OpenCode** | `AGENTS.md`, `.agents/skills/*/SKILL.md` | `./scripts/install-agents.sh --agent codex` |

---

## Repository Architecture

<details>
<summary>Inspect repository layout, 11 specialist agents, deterministic engine modules & test commands</summary>

```text
laravel-migrate/
├── plugin.json                              # Antigravity manifest
├── .claude-plugin/plugin.json               # Claude Code manifest
├── gemini-extension.json                    # Gemini CLI extension manifest
├── hermes/{plugin.yaml,__init__.py}         # Hermes native plugin wrapper
├── AGENTS.md / GEMINI.md / rules/AGENTS.md  # Universal & plugin safety rules
├── hooks/scripts/safety-guard.py            # Shared deterministic lifecycle guard
├── skills/{audit,plan,migrate,verify}/SKILL.md
├── agents/                                  # 11 specialist agent roles:
│   ├── migration-orchestrator.md            ├── laravel-source-analyst.md
│   ├── laravel-go-specialist.md             ├── laravel-rust-specialist.md
│   ├── database-analyst.md                  ├── package-compatibility-analyst.md
│   ├── behaviour-analyst.md                 ├── architecture-reviewer.md
│   ├── parity-reviewer.md                   ├── deployment-reviewer.md
│   └── test-engineer.md
├── engine/
│   ├── project-discovery/discover.py        # PHP source & official Go/Rust target detector
│   ├── source-analysis/audit_laravel.py     # Deep static + --run-artisan PHP auditor
│   ├── source-analysis/package_advisor.py   # Package alternatives & live Go/Rust versions
│   ├── framework-intelligence/discover.py   # Target AGENTS.md / skills / version extractor
│   ├── checkpoint-manager/state_manager.py  # State, drift, approve-plan & scope gates
│   ├── contract-store/contracts.py          # Contract store & stateful HTTP session client
│   ├── behaviour-capture/capture.py         # Static & live HTTP/workflow/HMAC/CLI capture
│   ├── database-comparator/compare_database.py # SQLite/Postgres/MySQL schema, delta & migrations
│   ├── differential-runner/runner.py        # Strict HTTP/JSON/header/CLI parity runner
│   ├── migration-planner/planner.py         # Dependency-ordered planner & compatibility matrix
│   ├── target-adapters/{adapter,scaffold_target,security_scan}.py # Code/migration generator, native gates & security scan
│   ├── deployment-generator/generator.py    # Docker, Compose, systemd, workers, cron & cutover docs
│   └── reporting/parity_report.py           # Parity report & Compatibility Ledger aggregator
├── scripts/                                 # CLI wrappers, DB snapshotting & install-agents.sh
├── references/                              # Continuity, Pragmatic SOLID, parity & security specs
├── ROADMAP.md                               # Phase 1–8 implementation & hardening roadmap
├── CONTRIBUTING.md                          # Contributor workflow & local validation checklist
├── CODE_OF_CONDUCT.md                       # Contributor Covenant v2.1
├── SECURITY.md                              # Vulnerability disclosure & safety boundaries
├── CHANGELOG.md                             # Version history and milestone release notes
└── tests/                                   # Automated unit, integration & E2E tests
```

### Local Validation Commands

```bash
# Run full automated test suite (unit, integration & toolchain-gated E2E tests)
python3 -m unittest discover -s tests -p "test_*.py" -v

# Check shell script syntax
bash -n scripts/*.sh

# Validate plugin manifests
claude plugin validate .
agy plugin validate .
```

</details>

---

## Contributing, Security & License

- **Contributing**: See [CONTRIBUTING.md](CONTRIBUTING.md) for local setup, PR requirements, and required checks.
- **Code of Conduct**: All contributors must follow [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
- **Security Policy**: Report vulnerabilities privately via [SECURITY.md](SECURITY.md) / [GitHub Security Advisories](https://github.com/devravik/laravel-migrate/security/advisories/new).
- **Changelog**: See [CHANGELOG.md](CHANGELOG.md) for release notes (`v0.1.0`).
- **License**: MIT — see [LICENSE](LICENSE).
