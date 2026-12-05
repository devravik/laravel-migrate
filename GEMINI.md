# Laravel Migrate — Gemini CLI Instructions

Follow the universal instructions in `AGENTS.md` as the primary specification.

## Gemini CLI Integration Notes

- Extension manifest: `gemini-extension.json`
- Custom commands: `commands/laravel-migrate/*.toml` (`/laravel-migrate:audit`, `/laravel-migrate:plan`, `/laravel-migrate:migrate`, `/laravel-migrate:verify`)
- Portable Agent Skills: `skills/*/SKILL.md`
- Always execute deterministic discovery scripts (`scripts/detect-target.sh`, `scripts/inspect-framework.sh`) before making architectural or migration claims, and persist results in `.laravel-migrate/`.
