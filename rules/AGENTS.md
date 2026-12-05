# Laravel Migrate Safety & Architecture Rules

When running a Laravel PHP to Laravel Go or Laravel Rust migration using `laravel-migrate`:

1. **Protect the PHP Source**: Never modify files inside the detected Laravel PHP source directory during audit, planning, migration, or verification.
2. **Protect Production Data**: Never execute migrations, verification replays, or write queries against a production database. Operate only on isolated database clones or test containers. Never drop or truncate tables automatically.
3. **Database Continuity by Default**: Preserve existing table names, column names, primary/foreign keys, constraints, triggers, decimal precision, and timestamps unless explicitly instructed otherwise.
4. **Framework-Native Authority**: Always discover and read the target project's `AGENTS.md`, `.agents/skills/`, and version-matched documentation (persisted in `.laravel-migrate/framework-intelligence/`) before planning or implementing any Go or Rust feature. Never guess Go or Rust framework APIs from PHP Laravel habits.
5. **Verify Framework Identity**: Never assume an arbitrary Go or Rust folder is a Laravel Go or Laravel Rust project. Confirm official framework manifests, bootstrap files, and instructions via `scripts/detect-target.sh` and `scripts/inspect-framework.sh`.
6. **Evidence-Backed Completion**: Never mark a feature `verified` based on compilation alone. Require native formatting, linting/vetting, native feature tests, behavioural contract parity, database delta parity, and security/authorization checks.
7. **Persistent Cross-Session State**: Store audit findings, framework intelligence, contracts, plans, and progress in `.laravel-migrate/` so work resumes cleanly across sessions and across different coding agents.
8. **Informed Pre-Implementation Approval & Scope-Change Gate**: Before writing target Go or Rust code, present the complete plan, database migration timeline, and third-party package alternatives/fallback strategies (`package-recommendations.json` + `migration-plan.md`) to the developer and record explicit approval via `state_manager.py approve-plan`. If any new package, feature, schema change, or architectural deviation outside the approved plan is discovered during implementation, STOP, inform the developer, and obtain confirmation via `state_manager.py propose-scope-change --confirm` before proceeding.
