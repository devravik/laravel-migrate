# Laravel Migrate

**Local, agentic Laravel PHP -> Laravel Go / Laravel Rust migration toolkit.**

Laravel Migrate operates directly inside your local development workspace alongside your existing Laravel PHP application. It combines deterministic engineering infrastructure (project detection, source auditing, framework intelligence discovery, persistent state, behavioural contracts, and safety hooks) with framework-native AI agent workflows.

---

## Key Design Principles

- **Local-First & Workspace-Root Execution**: Open your agent in the parent workspace containing `my-laravel-app/`. The toolkit detects the PHP source and inspects or initializes a sibling target (`my-laravel-app-go/` or `my-laravel-app-rust/`).
- **Framework-Native Authority**: Instead of translating PHP syntax into generic Go/Rust, the toolkit dynamically discovers the installed target's `AGENTS.md`, `.agents/skills/`, exact version, and documentation, building a version-pinned capability profile before any code is written.
- **Database Continuity by Default**: Preserves existing schema, column names, keys, constraints, precision, and records for safe production cutover.
- **Deterministic Verification & Safety Guards**: Persists all state in `.laravel-migrate/` across sessions and protects PHP source files and production databases via lifecycle hooks.
- **Universal Agent Compatibility**: One repository works natively across **Claude Code**, **Antigravity**, **Gemini CLI**, **Hermes Agent**, **OpenAI Codex**, **Cursor**, **OpenCode**, and any `agentskills.io` / `AGENTS.md` agent.

---

## Supported Coding Agents

| Agent / Runtime | Discovery Mechanism | Installation / Usage |
| :--- | :--- | :--- |
| **Claude Code** | `.claude-plugin/plugin.json`, `skills/`, `agents/`, `hooks/hooks.json` | `claude plugin install /path/to/laravel-migrate` (or `claude --plugin-dir /path/to/laravel-migrate`) |
| **Antigravity (AGY)** | `plugin.json`, `skills/`, `agents/`, `rules/AGENTS.md`, `hooks.json` | `agy plugin install /path/to/laravel-migrate` |
| **Gemini CLI** | `gemini-extension.json`, `GEMINI.md`, `skills/`, `commands/` | `gemini extensions install /path/to/laravel-migrate` (or `gemini extensions link`) |
| **Hermes Agent** | `AGENTS.md`, `.agents/skills` (`~/.hermes/skills/` or `.agents/skills/`) | `./scripts/install-agents.sh --agent hermes` or symlink into `~/.hermes/skills/` |
| **OpenAI Codex / Cursor / OpenCode** | `AGENTS.md`, `.agents/skills/*/SKILL.md` | `./scripts/install-agents.sh --agent codex` / `--workspace /path/to/project` |
| **`skills.sh` (`npx skills`)** | `skills/{audit,plan,migrate,verify}/SKILL.md` | `npx skills add devravik/laravel-migration` (plus clone to `~/.local/share/laravel-migrate` for `engine/`) |

---

## Commands & Workflow

1. **Audit source & detect targets** (`/laravel-migrate:audit`)
   - Detects Laravel PHP app(s), versions, Composer/NPM packages, routes, models, migrations, jobs, events, tests, database driver, and any sibling Go/Rust targets.
   - Saves `.laravel-migrate/state.json`, `.laravel-migrate/source-fingerprint.json`, and `.laravel-migrate/audit/`.
2. **Plan target architecture** (`/laravel-migrate:plan --target=go` or `--target=rust`)
   - Runs Framework Intelligence discovery on the Go/Rust target (`AGENTS.md`, `.agents/skills/`, version, validation commands).
   - Produces a feature-by-feature native architecture plan in `.laravel-migrate/plans/{go,rust}/`.
3. **Migrate incrementally** (`/laravel-migrate:migrate --target=go` or `--target=rust`)
   - Implements complete vertical features following native target skills and Pragmatic SOLID rules.
   - Formats, lints, compiles, and tests each feature natively.
4. **Verify parity** (`/laravel-migrate:verify`)
   - Runs deterministic build, test, behavioural, database delta, security, and deployment readiness checks.

---

## Repository Structure

```text
laravel-migrate/
├── plugin.json                     # Antigravity plugin manifest
├── .claude-plugin/plugin.json      # Claude Code plugin manifest
├── gemini-extension.json           # Gemini CLI extension manifest
├── AGENTS.md                       # Universal agent instructions
├── GEMINI.md                       # Gemini CLI context bridge
├── .agents/skills -> ../skills     # Universal skill discovery symlink
├── rules/AGENTS.md                 # Plugin always-on safety rules
├── hooks.json                      # Antigravity lifecycle hooks
├── hooks/hooks.json                # Claude Code lifecycle hooks
├── hooks/scripts/safety-guard.py   # Shared deterministic safety guard
├── commands/laravel-migrate/*.toml # Gemini CLI slash commands
├── skills/{audit,plan,migrate,verify}/SKILL.md
├── agents/*.md                     # 11 specialist agent definitions
├── engine/                         # Deterministic Python core (M1 + M2 + stubs for M3+)
├── scripts/                        # CLI wrappers & cross-agent installer
├── targets/{go,rust}/              # Target discovery, rules, and verification guides
├── references/                     # Equivalence, SOLID, security, and deployment specs
└── tests/                          # Automated unit & integration tests
```

---

## Milestones

- **M1 (Implemented)**: Multi-agent plugin foundation, workspace & Laravel source detection, official Go/Rust target verification, static Laravel source audit, persistent `.laravel-migrate/` state & source drift detection.
- **M2 (Implemented)**: Framework Intelligence discovery (`AGENTS.md`, `.agents/skills/`, framework versions, conventions, validation commands).
- **M3 (Implemented)**: Behaviour capture (`capture.py`), contract store (`contracts.py`), SQLite/schema database snapshot & delta comparator (`compare_database.py`), and differential HTTP replay runner (`runner.py`).
- **M4–M5 (Implemented)**: Dependency-ordered framework-native planner & package compatibility matrix (`planner.py`), Go/Rust target reconciliation, quality gate runner, and PHP runtime independence verification (`adapter.py`).
- **M6 (Implemented)**: Multi-stage Docker/Compose/systemd/worker/scheduler/rollback deployment generator & readiness verifier (`generator.py`) and final parity report aggregator (`parity_report.py`).

---

## Development & Verification

```bash
# Run automated test suite
python3 -m unittest discover -s tests -p "test_*.py" -v

# Validate Antigravity plugin manifest & skills
agy plugin validate . --strict

# Validate Claude Code plugin manifest & skills
claude plugin validate .
```
