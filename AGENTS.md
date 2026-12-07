# Laravel Migrate - Universal Agent Instructions

Laravel Migrate is a local, agentic migration toolkit for porting existing **Laravel PHP** applications to native **Laravel Go** or **Laravel Rust** with deterministic verification and zero production data loss.

## Core Architecture Principles

1. **Three Independent Sources of Truth**
   - **Original PHP Application**: Defines what the application must continue to do.
   - **Official Target Framework Instructions**: Defines how the Go or Rust application must be written (`AGENTS.md`, `.agents/skills/`, and version-matched docs inside the target project).
   - **Behavioural Contracts & Verification**: Proves that the target preserves behaviour, database transitions, security boundaries, and deployment readiness.
2. **Framework-Native, Not Syntax Translation**
   - Never copy or hardcode Laravel Go or Laravel Rust APIs from memory or PHP assumptions.
   - Always run framework intelligence discovery against the initialized/detected target first and load its native `.agents/skills/` before writing code.
   - Apply **Pragmatic SOLID** (see `references/pragmatic-solid.md`): cohesive handlers/services/models, explicit error handling, no speculative repository wrappers or artificial interfaces.
3. **Workspace-Root Execution**
   - Prefer running from the workspace root containing the Laravel PHP app (e.g. `workspace/my-app/`) and sibling target (`workspace/my-app-go/` or `workspace/my-app-rust/`).
   - Never assume an arbitrary Go or Rust folder is a Laravel Go/Rust app; verify official framework identity first.
   - Persist all state, fingerprints, framework intelligence, contracts, plans, and reports under `.laravel-migrate/`.

## Non-Negotiable Safety Rules

- **Never modify source PHP files** during audit, planning, migration, or verification.
- **Never write to a production database** during audit or verification; test only against isolated database clones/snapshots.
- **Never drop or truncate production tables or databases** automatically.
- **Preserve database continuity by default** (existing tables, columns, primary/foreign keys, decimal precision, timestamps, constraints, triggers).
- **Never claim a feature is migrated without evidence** (compiled, formatted, linted, tested natively, and verified against behavioural/DB contracts).
- **Never silently skip a failed verification**; report `verified`, `partially_verified`, `unverified`, `blocked`, or `failed` honestly.
- **Never overwrite existing target work** without inspecting and diffing it first.
- **Never implement target code before developer plan & package sign-off** (`state_manager.py approve-plan`), and **never introduce out-of-plan features, packages, or schema changes** without informing the user and confirming (`state_manager.py propose-scope-change --confirm`).
- **Never deploy without explicit developer approval.**

## Workflows (Skills)

| Operation | Skill | Slash Command (Plugin Runtimes) |
| :--- | :--- | :--- |
| Audit source & detect targets | `skills/audit/SKILL.md` | `/laravel-migrate:audit` |
| Plan target architecture | `skills/plan/SKILL.md` | `/laravel-migrate:plan --target=go\|rust` |
| Implement native migration | `skills/migrate/SKILL.md` | `/laravel-migrate:migrate --target=go\|rust` |
| Verify behavioural & DB parity | `skills/verify/SKILL.md` | `/laravel-migrate:verify` |

## Cross-Agent Compatibility

This repository supports **Claude Code**, **Antigravity**, **Gemini CLI**, **Hermes Agent**, **OpenAI Codex**, **Cursor**, **OpenCode**, and any `agentskills.io` / `AGENTS.md`-compatible coding agent:
- **Skills**: `skills/*/SKILL.md` (open `agentskills.io` standard; symlinked at `.agents/skills`)
- **Rules**: `AGENTS.md`, `GEMINI.md`, `rules/AGENTS.md`
- **Manifests**: `plugin.json` (Antigravity), `.claude-plugin/plugin.json` (Claude Code), `gemini-extension.json` (Gemini CLI)
- **Hooks**: `hooks.json` (Antigravity) & `hooks/hooks.json` (Claude Code) backed by `hooks/scripts/safety-guard.py`
- **Deterministic Engine & Scripts**: `engine/` and `scripts/` (standard Python 3 + POSIX Bash, zero external server dependency)

## Naming, Code Style & Writing Hygiene

- **Practical Domain Naming Only**: Name files, test modules, test methods, functions, fixtures, CLI options, and code comments after the domain capability or behavior they implement or test (for example, `tests/test_static_php_audit_parity.py` and `def test_multiline_route_group_prefixes()`), NOT after roadmap/milestone/ticket identifiers (`test_m95`, `M101:`, `Phase 17`). Keep milestone tracking strictly inside `ROADMAP.md`, commit summaries, or PR notes.
- **No AI Slop or Decorative Punctuation**: Avoid emdashes (`—`), en-dashes (`–`), decorative emojis, and conversational narration/filler (`Wait:`, `Whoa:`, `Now let's`) in code comments, docstrings, CLI help strings, reports, skills, and documentation. Prefer plain ASCII punctuation (`-`, `:`, `,`, `;`, or short direct sentences).
- **Focused Comments**: Explain non-obvious invariants or why a constraint exists, not stream-of-consciousness reasoning.

## Development & Validation Commands

When modifying this toolkit repository itself:
- Run test suite: `python3 -m unittest discover -s tests -p "test_*.py" -v`
- Validate Antigravity plugin: `agy plugin validate .`
- Validate Claude Code plugin: `claude plugin validate .`
