# Laravel Rust Target Discovery

## Detection Rules

Do not treat any Rust crate as Laravel Rust. Verify **all** applicable signals:
1. `Cargo.toml` exists and declares the official Laravel Rust dependency (`laravel` / `laravel-rust` crates with Axum/Tokio).
2. `src/app.rs` exists (typically using `Application::configure()`).
3. `AGENTS.md` and/or `.agents/skills/` exist with Rust framework skills (`writing-laravel-rust-apps`, `database-and-models`, etc.).

## Initialization (When Missing)

Run from the workspace root after user confirmation:
```bash
laravel new <app-name>-rust --rust
```
Immediately inspect the newly generated project with `engine/framework-intelligence/discover.py` and record its exact crate version and `Cargo.lock` state.
