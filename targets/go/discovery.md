# Laravel Go Target Discovery

## Detection Rules

Do not treat any Go repository as Laravel Go. Verify **all** applicable signals:
1. `go.mod` exists and declares a Laravel Go framework dependency (e.g. `laravel` / `github.com/laravel/go`).
2. `bootstrap/app.go` exists (typically calling `bootstrap.Options()`).
3. `AGENTS.md` and/or `.agents/skills/` exist with Go framework skills (`writing-laravel-go-apps`, `database-and-models`, etc.).

## Initialization (When Missing)

Run from the workspace root after user confirmation:
```bash
laravel new <app-name>-go --go
```
Immediately inspect the newly generated project with `engine/framework-intelligence/discover.py` and record its exact Go module version and `go.sum` state.
