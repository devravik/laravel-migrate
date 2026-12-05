# Contributing to Laravel Migrate

Thank you for contributing to **Laravel Migrate**! This project provides a deterministic Python analysis/verification engine, safety guardrails, and cross-agent skills for migrating Laravel PHP applications to Laravel Go or Laravel Rust.

---

## Ground Rules Before You Start

1. Read [AGENTS.md](AGENTS.md) and our [Code of Conduct](CODE_OF_CONDUCT.md).
2. `main` is a protected branch—all changes must arrive via a Pull Request with passing CI checks (`python-engine`, `go-framework`, `rust-framework`).
3. Keep the Python `engine/` and hook layer dependency-free (standard library Python 3 + POSIX Bash only) so skills remain portable across AI agent runtimes without virtualenv setup.
4. Follow strict **Verification Truthfulness**: never relax test assertions, never convert missing/partial evidence into `"verified"`, and keep unsupported features explicitly marked `"unverified"`.

---

## Development Setup

### Prerequisites

- **Required**: Python 3.11+ (`python3`) and POSIX `bash`
- **Optional (for full local E2E execution)**:
  - `php` (8.2+) with `pdo_sqlite` / `sqlite3`
  - `go` (1.24+)
  - `rustc` + `cargo`
  - `laravel` installer CLI (`laravel new --go` / `--rust`)
  - Agent CLIs if installed locally: `claude`, `agy`

### Clone & Branch

```bash
git clone https://github.com/devravik/laravel-migration.git
cd laravel-migration
git checkout -b feat/your-change
```

---

## Local Validation Checklist

Run the full validation suite before opening a PR (clear HTTP proxy env vars if local loopback tests run in a proxied shell):

```bash
# 1. Full unit, integration, and toolchain-gated E2E test suite
env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY \
  python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. Shell script syntax
bash -n scripts/*.sh

# 3. Python bytecode compile across engine, hooks, tests & scripts
python3 -m compileall -q engine hooks tests scripts

# 4. Plugin manifest validation (when CLIs are available)
claude plugin validate .
agy plugin validate .
```

> **Note**: Tests touching external toolchains (`laravel`, `go`, `cargo`, `php`) skip cleanly when a binary is absent, while running full verification automatically whenever those toolchains exist on `PATH` or in CI jobs (`go-framework`, `rust-framework`). Never weaken assertions inside E2E tests.

---

## Code & Plugin Conventions

- **Engine modules (`engine/`)**: Deterministic CLI tools returning structured JSON schemas (`schema_version`, clear statuses: `verified`, `partially_verified`, `unverified`, `blocked`, `failed`). Never modify a user's source PHP repository or touch production databases.
- **Cross-agent compatibility**: Preserve parity across `plugin.json` (Antigravity), `.claude-plugin/plugin.json` (Claude Code), `gemini-extension.json` / `commands/` (Gemini CLI), `hermes/` (Hermes), and `skills/` + `.agents/skills` (`skills.sh`).
- **Safety hooks (`hooks/scripts/safety-guard.py`)**: Keep hook validation fail-closed on corrupt/malformed inputs and cover both Antigravity (`hooks.json`) and Claude Code (`hooks/hooks.json`).
- **Documentation & Roadmap**: Update `README.md` only with verified, implemented behavior, and keep `ROADMAP.md` aligned with actual shipped test coverage.

---

## Pull Request Process

1. Rebase or merge latest `origin/main` so your branch is up to date.
2. Ensure all automated tests, syntax checks, and manifest validators pass locally.
3. Fill out the PR template accurately, listing any toolchain-gated tests that skipped locally.
4. Keep PRs focused (one milestone, bugfix, or doc improvement per PR) with clear commit messages.
