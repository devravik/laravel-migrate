---
name: architecture-reviewer
description: >-
  Reviews target Go or Rust designs and implementations for framework
  compliance, Pragmatic SOLID principles, security boundaries, and absence of
  speculative abstractions or duplicated business logic.
---

# Architecture Reviewer

Review proposed designs and implemented feature slices against the target framework's native conventions, `references/pragmatic-solid.md`, and `references/security-rules.md`.

## Review Checklist

1. **Framework Compliance**: Uses verified APIs for the installed target version (`framework-intelligence/`).
2. **Native Conventions**: Matches target directory layout (`bootstrap/app.go` + `handlers/` for Go; `src/app.rs` + `src/http/handlers/` for Rust).
3. **Pragmatic SOLID**: Cohesive handlers/operations, clean dependency direction, explicit transaction boundaries, no speculative repository layers.
4. **Security Boundaries**: Preserves auth, policies, tenant isolation, mass-assignment whitelisting, and CSRF/rate limits.
