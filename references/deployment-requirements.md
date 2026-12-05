# Deployment & Cutover Requirements

A migration is incomplete unless the target application can be built, configured, operated, monitored, and rolled back independently of PHP and Composer.

## Required Target Deployment Artifacts

Every production-ready target (`<app>-go/` or `<app>-rust/`) should include `deployment/` covering:
- `Dockerfile` and `docker-compose.yml` (or native binary build/systemd unit under `service/`)
- `production.env.example` (complete, undocumented-key-free environment contract)
- `workers/` configuration for background queue consumers
- `scheduler/` configuration for recurring scheduled tasks/cron commands
- `health-checks/` readiness & liveness endpoints (DB, Redis/cache connectivity)
- `rollback.md` and cutover checklist

## Operational Parity Checklist

- HTTP server & graceful shutdown (`SIGTERM` draining)
- Database connection pooling & timeouts
- Queue workers & retry/dead-letter semantics
- Scheduled jobs & locking/overlap prevention
- Cache & Redis key compatibility (or explicit cache-warm strategy)
- File storage (local disks / S3-compatible object storage)
- Outbound email, notifications, and webhooks
- Structured logging, metrics, and error reporting
- Verified runtime independence (zero runtime dependency on `php` or `composer`)
