# Laravel Go Architecture Rules

1. **Follow `AGENTS.md` and `.agents/skills/` first**: Read `writing-laravel-go-apps` and topic-specific skills in the target project before designing handlers, models, or services.
2. **Resource-oriented handlers**: Keep handlers in `handlers/` lean, delegating business workflows to focused functions or `services.New` / `services.From(ctx)` services.
3. **Explicit error handling**: Propagate errors cleanly with context; never swallow database or transaction failures.
4. **Pragmatic interfaces**: Introduce Go interfaces only at genuine boundaries (e.g., external payment/mail gateways or test seams), not one interface per model/struct.
5. **Framework validation & auth**: Use the framework's native validation APIs and authorization policies rather than hand-rolled parsing.
6. **Database continuity**: Map models and migrations to preserve existing production table names, column names, types, precision, constraints, and foreign keys.
