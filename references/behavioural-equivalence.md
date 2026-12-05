# Behavioural Equivalence Specification

Mathematically exhaustive equivalence across every possible execution path is impossible with finite tests. Instead, Laravel Migrate enforces **evidence-backed behavioural parity** across discovered routes, workflows, contracts, and side effects.

## Contract Dimensions

Every feature contract in `.laravel-migrate/contracts/` tracks:
1. **HTTP Response Parity**: Status codes, content types, JSON field names/types/nullability, pagination envelopes, redirects, and headers.
2. **Validation Parity**: Required fields, constraints, HTTP 422 error keys, and error payload shapes.
3. **Authorization Parity**: Unauthenticated (`401`/redirect) vs. unauthorized (`403`) vs. authorized outcomes, including policy scopes and tenant isolation.
4. **Database Delta Parity**: Inserted, updated, soft-deleted, and deleted rows, timestamps, and foreign-key relations.
5. **Transaction Parity**: Rollback guarantees on partial failures.
6. **Side-Effect Parity**: Dispatched queued jobs, emitted events, outbound emails/notifications, and webhook payloads.

## Verification Statuses

- `verified`: All required contract checks, native tests, and database delta checks passed after the latest code change.
- `partially_verified`: Native tests pass, or subset of contract checks passed, with explicit remaining gaps documented.
- `unverified`: Code exists/compiles, but behavioural parity has not been executed.
- `blocked`: Missing dependency, external service, or unsupported package prevents testing.
- `failed`: Observed discrepancy against source contract or failing test/check.
