# Laravel Go Verification Gates

Confirm the exact commands in `<target>/AGENTS.md` before running:

1. **Formatting**: `gofmt -l .` (must produce no unformatted files)
2. **Static analysis**: `go vet ./...`
3. **Unit & Feature Tests**: `go test ./...` (using `tests.New(t)` and framework fakes for queues/mail/events)
4. **Frontend (if present)**:
   - `npm run types:check`
   - `npm run check`
   - `npm run build`
5. **Runtime Independence**: Built binary runs cleanly without `php` or `composer` installed/invoked.
