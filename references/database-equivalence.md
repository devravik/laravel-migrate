# Database Continuity & Equivalence Policy

**Default Strategy: Database Continuity.** When migrating a production Laravel PHP application to Laravel Go or Laravel Rust, the target application must work directly with the existing production schema and records without requiring destructive data conversion.

## Mandatory Continuity Rules

1. **Preserve schema identity**: Do not rename tables or columns merely to match a target ORM naming convention.
2. **Preserve constraints & precision**: Maintain primary keys, foreign keys, unique indexes, check constraints, triggers, decimal/numeric scale & precision, enum representations, and nullable defaults.
3. **Preserve timestamps & soft deletes**: Match `created_at`, `updated_at`, and `deleted_at` column semantics and timezone handling.
4. **Preserve transaction boundaries**: Keep multi-table writes atomic identically to the PHP source.
5. **Never drop or recreate production tables** automatically.
6. **Replicate historical migrations in exact chronological order**: Port every PHP migration in `database/migrations/` (and any squashed `database/schema/*.sql`) into the target's `database/migrations/` using the target framework's native schema builder (`database-and-models` skill), preserving exact migration IDs/timestamps (`YYYY_MM_DD_NNNNNN_name`) and cumulative schema transitions (creates, alters, drops, renames, constraints, indexes).
   - Running `laravel migrate` on a **fresh** target database must yield a schema identical to the PHP source (`compare-schemas`).
   - Running `laravel migrate` against an **existing production database** at cutover must recognize all historical migrations as already applied and execute only **new** migrations going forward (`compare-migrations`).
7. **Preserve data-format & cryptographic compatibility**:
   - **Polymorphic `*_type` columns**: Preserve literal PHP class strings (e.g. `App\Models\User`) or `Relation::enforceMorphMap` aliases identically on read/write.
   - **Encrypted casts (`Crypt` / `encrypted`)**: Support Laravel `APP_KEY` AES-256-CBC/GCM JSON `{iv, value, mac, tag}` payloads when reading/writing encrypted columns.
   - **Password hashes & tokens**: Support `$2y$` bcrypt / Argon2id hashes, Sanctum `{id}|{plainText}` SHA-256 token hashing, and `URL::temporarySignedRoute` HMAC-SHA256 query verification.
   - **SoftDeletes & PHP `serialize()`**: Enforce `deleted_at IS NULL` default scoping on soft-deleted tables and drain/convert PHP-serialized `jobs` or `sessions` before cutover.

## Verification vs. Production Isolation

- **Verification environment**: Restore the exact same baseline snapshot into **two independent, isolated test databases** (one for PHP source replay, one for Go/Rust target replay), run identical action sequences, and compare post-action table diffs (`compare-database.py`).
- **Production cutover**: Switch traffic cleanly to the new application against the existing production database after a validated backup, write-freeze/maintenance window, consistency check, smoke tests, and verified rollback path back to PHP. Do not run both apps as concurrent writers unless dual-write conflict resolution is explicitly engineered.
