# Security Policy

## Supported Versions

Only the latest state on the `main` branch receives security updates and fixes:

| Version / Branch | Supported |
| :--- | :--- |
| `main` | Yes |
| Older commits / unmaintained forks | No |

---

## Reporting a Vulnerability

**Please do not report security vulnerabilities via public GitHub issues or pull requests.**

Instead, use GitHub's private Security Advisory channel:

- https://github.com/devravik/laravel-migration/security/advisories/new

Include as much detail as possible:

- Affected module or script (e.g., `hooks/scripts/safety-guard.py`, `engine/deployment-generator/generator.py`, `engine/database-comparator/compare_database.py`)
- Reproduction steps, sample redacted payload, or threat model bypass vector
- Impact (e.g., hook bypass, unintended PHP source write, secret leakage in Docker context/logs, false `verified` gate)

We aim to acknowledge reports within 72 hours and coordinate a fix before public disclosure.

---

## Security & Safety Boundaries in Laravel Migrate

Contributors and users should understand the toolkit's design boundaries:

- **Workflow hooks (`hooks/scripts/safety-guard.py`)**: Provide fail-closed `PreToolUse` guardrails in supported runtimes (Claude Code and Antigravity). They are **not** OS/container sandboxes; run untrusted builds and migrations inside isolated clones/containers.
- **Database snapshots & differential replay**: Always point verification scripts only at isolated database clones or staging snapshots—never production databases.
- **Runtime Artisan inspection (`--run-artisan`)**: Boots target Laravel PHP code using sanitized test env defaults, which can still execute application service providers; run only against trusted or isolated checkouts.
- **Deployment artifacts & `.dockerignore`**: Generated `.dockerignore` excludes `.env*`, `.git/`, `.laravel-migrate/`, `*.sqlite*`, `*.key`, and `*.pem`. Never commit secrets, `.env` files, or API keys in issues, PRs, or fixture tests.
