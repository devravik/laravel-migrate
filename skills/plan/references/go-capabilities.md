# Laravel Go Capabilities Reference

> **Authority Note**: This file is a structural discovery checklist, **not** an API reference. Always inspect the target project's actual `AGENTS.md`, `.agents/skills/`, `go.mod`, and local framework documentation via `engine/framework-intelligence/discover.py` before writing code.

## Expected Framework Signatures

- `go.mod` referencing the official Laravel Go module
- `bootstrap/app.go` with `bootstrap.Options()`
- `AGENTS.md` and `.agents/skills/` containing native skills such as:
  - `writing-laravel-go-apps`
  - `database-and-models`
  - `validation-and-input`
  - `auth-and-authorization`
  - `queues-and-workflows`
  - `testing-laravel-go-apps`
  - `inertia-frontend`

## Native Architecture Conventions

- **Bootstrap**: `bootstrap/app.go`
- **Routing**: `routes/web.go`, `routes/api.go`, `routes/channels.go`
- **Handlers**: Resource-oriented packages under `handlers/`
- **Models & Policies**: `models/` (with policies alongside models or in `policies/` per target convention)
- **Services**: Focused services via `services.New` and `services.From(ctx)`
- **Async & Console**: `commands/`, `jobs/`, `events/`, `listeners/`
- **Database**: `database/migrations/`, `database/seeders/`, `database/factories/`
- **Tests**: `tests/feature/` using `tests.New(t)` and framework fakes

## Validation Baseline

Confirm exact commands in `<target>/AGENTS.md`:
- `gofmt -w .`
- `go vet ./...`
- `go test ./...`
- Frontend (if Inertia/Vite): `npm run types:check`, `npm run check`, `npm run build`
