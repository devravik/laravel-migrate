# Changelog

All notable changes to **Laravel Migrate** are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-05

### Added
- **Multi-Agent Toolkit & Plugin Manifests (`M1`)**:
  - Universal skills (`skills/{audit,plan,migrate,verify}/SKILL.md` symlinked at `.agents/skills`), subagent specs (`agents/*.md`), universal instructions (`AGENTS.md`, `GEMINI.md`, `rules/AGENTS.md`), Gemini CLI extension/commands (`gemini-extension.json`, `commands/laravel-migrate/*.toml`), Claude Code plugin manifest & hooks (`.claude-plugin/plugin.json`, `hooks/hooks.json`), Antigravity manifest & hooks (`plugin.json`, `hooks.json`), and Hermes wrapper (`hermes/`).
- **Deterministic Discovery & Deep Laravel Audit (`M1`, `M2`, `M7`, `M9`, `M14`, `M22`, `M23`)**:
  - Strict framework verification (`engine/project-discovery/discover.py`) distinguishing real Laravel PHP, official Laravel Go (`go.laravel.com`), and official Laravel Rust targets.
  - Framework intelligence extractor (`engine/framework-intelligence/discover.py`) reading `AGENTS.md`, `.agents/skills/`, `version.json`, and baseline commands.
  - Deep Laravel source analyzer (`engine/source-analysis/audit_laravel.py`) covering recursive `routes/**/*.php`, resource routes, FormRequests, Policies/Gates, Spatie RBAC, commands, schedules, mails, notifications, webhooks, observers, events, queues, broadcasts, Flysystem disks, Livewire/Inertia/Vite configs, `Crypt`/morph/`$2y$`/`$argon2id$` compatibility, package replacement advisory (`package_advisor.py`), optional sanitized `--run-artisan` reconciliation, and external integration metadata.
- **Migration Planning, Plan Approval & Safety Guardrails (`M4`, `M8`, `M10`, `M14`)**:
  - Dependency-ordered feature planning (`engine/migration-planner/planner.py`) with cycle detection (`dependency_cycles` and `dependency_cycle_resolutions`) and plan/package sign-off gates (`approve-plan`, `propose-scope-change --confirm`) enforced fail-closed by `hooks/scripts/safety-guard.py`.
- **Database Continuity, History & Differential Replay (`M3`, `M10`, `M11`, `M12`, `M17`, `M19`, `M27`)**:
  - Cumulative migration DDL timeline & history comparator (`compare-migrations`, `compare-applied-migrations` with batch parity).
  - SQLite, PostgreSQL (`pg_catalog` repeatable-read JSON snapshot + `pg_dump` fallback), and MySQL catalog/schema/delta comparison supporting composite FKs + `ON DELETE`/`ON UPDATE` actions, partial/expression indexes, BLOB hashing, multiset PK-less row deltas, and sequence continuity (`check_sequence_continuity`).
  - Behavioral contract capture, read-only `shadow-replay`, strict JSON/header/`Set-Cookie`/`422`/pagination/decimal/binary parity assertions, per-field normalization policies, `Crypt` AES-CBC/GCM + `APP_PREVIOUS_KEYS` rotation, signed URLs, PHP `serialize()` classification, cross-tenant negative IDOR probes, and worker soak probes (`M26`, `M28`).
- **Deployment Generation, Compatibility Ledger & Strict Reporting (`M6`, `M15`, `M16`, `M18`, `M21`, `M24`, `M29`)**:
  - Target-aware `Dockerfile`, `.dockerignore`, conditional `docker-compose.yml` (Redis/worker when needed), `production.env.example`, `systemd`, `rollback.md`, `cutover-checklist.md`, CI workflows, runtime probe verifier (`verify --verify-runtime`), and expand-contract cutover rehearsal (`verify_cutover_rehearsal`).
  - Compatibility Ledger (`compatibility-ledger.json`) and 8-gate fail-closed Parity Report (`parity-report.{json,md}`).
- **Verification & Governance (`M20`, `M25`, `M30`–`M34`, `M37`)**:
  - Mandatory 9th `state_compatibility` parity gate (`M37`): `audit_laravel.py` resolves effective config drivers across `.env` + `config/*.php`, `planner.py` ingests `state_compatibility` into `plan.json` / `migration-plan.md`, `state_manager.py verify-state` records verification & rollback proof, and `parity_report.py` blocks `verified` on unverified/unapproved boundaries or missing rollback verification.
  - Hardened column normalization policies & single-transaction PostgreSQL snapshots: protected-column enforcement (`id`, FKs, tenant, financial, security/auth), finite non-negative `tolerance`, required pattern/transform presets for `deterministic`, `affected_row_count` reporting, single `REPEATABLE READ READ ONLY` `psql` snapshot (`\gexec`), separated table creation vs deferred `ALTER TABLE` foreign keys (circular FKs & multi-schema parity), and `binary_start_verified` vs `container_start_verified` / `compose_stack_start_verified` runtime separation.
  - Live Composer-installed Laravel framework interop (`Illuminate\Encryption\Encrypter` bidirectional `previousKeys()` rotation, `UrlGenerator::temporarySignedRoute`, `Hash`, `artisan migrate --force`), live PostgreSQL 16 generated-DDL multi-schema/circular-FK parity, live Docker container start + Compose JSON validation + `docker save` image secret scan + restart persistence probes (`tests/test_live_php_interop.py`, `tests/test_live_postgres_and_docker_runtime.py`).
  - Compiled Go & Rust E2E tests, scaffolded `laravel new --go` / `--rust` handler tests (`tests/test_e2e_real_laravel_migration.py`), and synthetic 6-archetype audit/planning corpus (`tests/fixtures/corpus/corpus.json` and `tests/test_corpus_compatibility.py`).
  - Open-source governance files (`CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`, GitHub issue/PR templates, `CODEOWNERS`, Dependabot, and 4-job CI including live `postgres:16` + Docker + PHP 8.3).
