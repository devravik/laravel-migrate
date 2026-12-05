# Security & Parity Rules

Security boundaries in the original Laravel PHP application must be preserved—never relaxed—in the Go or Rust target.

## Mandatory Security Checks

1. **Authentication & Session Parity**: Preserve token/session lifetimes, cookie flags (`HttpOnly`, `Secure`, `SameSite`), password hashing verification compatibility (e.g. bcrypt/argon2 hashes in existing `users` table), and logout/revocation behaviour.
2. **Authorization & Tenant Isolation**: Port every Laravel Policy, Gate, and middleware check (`auth`, `verified`, `can:...`, role/team scoping). Never trust client-supplied `user_id` or `tenant_id` without ownership enforcement.
3. **Mass Assignment & Input Validation**: Explicitly bind/whitelist allowed request fields via target typed structs/validators—never bind raw JSON maps directly to database models.
4. **SQL Injection & Raw Queries**: Use parameterized queries exclusively; audit any migrated `DB::raw` / `whereRaw` expressions.
5. **CSRF, Rate Limiting & Signed URLs**: Preserve CSRF protection on stateful routes, rate-limiting throttles, webhook signature verification, and signed URL validation.
6. **Secret Hygiene**: Never commit `.env` values, DB credentials, API keys, or session secrets into `.laravel-migrate/` reports or target source code.
