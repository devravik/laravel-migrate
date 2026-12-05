# Laravel Rust Capabilities Reference

> **Authority Note**: This file is a structural discovery checklist, **not** an API reference. Always inspect the target project's actual `AGENTS.md`, `.agents/skills/`, `Cargo.toml`, and local framework documentation via `engine/framework-intelligence/discover.py` before writing code.

## Expected Framework Signatures

- `Cargo.toml` referencing the official Laravel Rust crate(s) (Axum / Tokio / SQLx stack)
- `src/app.rs` with `Application::configure()`
- `AGENTS.md` and `.agents/skills/` containing native skills such as:
  - `writing-laravel-rust-apps`
  - `database-and-models`
  - `validation-and-input`
  - `auth-and-authorization`
  - `queues-and-workflows`
  - `testing-laravel-rust-apps`
  - `inertia-frontend`

## Native Architecture Conventions

- **Bootstrap**: `src/app.rs`
- **Routing**: `src/routes/web.rs`, `src/routes/api.rs`, `src/routes/channels.rs`
- **HTTP**: `src/http/handlers/` (lean CRUD handlers), `src/http/middleware/`
- **Models**: `src/models/` (keeping factories and policies close to models per target convention)
- **Async & Console**: `src/console/`, `src/events/`, `src/listeners/`, `src/jobs/` (per target layout)
- **Database**: `database/migrations/` (SQL migrations)
- **Tests**: `tests/` using `#[laravel::test]` and subsystem fakes

## Validation Baseline

Confirm exact commands in `<target>/AGENTS.md`:
- `cargo fmt`
- `cargo clippy --all-targets`
- `cargo test`
- Frontend (if Inertia/Vite): `npm run types:check`, `npm run check`, `npm run build`
