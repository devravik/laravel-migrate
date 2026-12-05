# Laravel Rust Verification Gates

Confirm the exact commands in `<target>/AGENTS.md` before running:

1. **Formatting**: `cargo fmt --check`
2. **Static analysis**: `cargo clippy --all-targets`
3. **Unit & Feature Tests**: `cargo test` (using `#[laravel::test]` and subsystem fakes)
4. **Frontend (if present)**:
   - `npm run types:check`
   - `npm run check`
   - `npm run build`
5. **Runtime Independence**: Compiled binary runs cleanly without `php` or `composer` installed/invoked.
