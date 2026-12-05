# Laravel Rust Architecture Rules

1. **Follow `AGENTS.md` and `.agents/skills/` first**: Read `writing-laravel-rust-apps` and topic-specific skills in the target project before writing handlers, models, or middleware.
2. **Shallow, cohesive structure**: Organize handlers under `src/http/handlers/` around standard CRUD actions; avoid speculative repository traits or dynamic dispatch wrappers.
3. **Concrete types & ownership**: Use typed request validation, idiomatic `Result` error propagation, and explicit transaction boundaries.
4. **Models, factories & policies**: Keep factories and authorization policies alongside `src/models/` where the target framework conventions prescribe.
5. **Never guess Rust APIs from PHP**: Confirm every macro, extractor, model method, and test helper against the installed version's docs.
6. **Database continuity**: Preserve existing production table names, column names, SQL types, precision, triggers, and foreign keys.
