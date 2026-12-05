# Pragmatic SOLID Architecture Policy

Apply SOLID principles to improve maintainability and testability **without fighting the target framework's native conventions** or introducing speculative abstraction layers.

## Principle Application

| Principle | Practical Guidance |
| :--- | :--- |
| **Single Responsibility** | Keep HTTP handlers lean; move multi-step business logic (e.g. payment orchestration, order creation) into cohesive service/operation functions or jobs. |
| **Open/Closed** | Extend behaviour via focused domain components, listeners, or strategies rather than patching unrelated handlers. |
| **Liskov Substitution** | Any alternate implementation of a gateway or contract interface must preserve identical error, transaction, and behavioural semantics. |
| **Interface Segregation** | Define small, focused interfaces/traits only where multiple implementations or real test seams exist-never create 1-to-1 repository interfaces for every model. |
| **Dependency Inversion** | Decouple core business rules from external HTTP/payment/storage providers where helpful, while letting models and queries use native framework idioms directly. |

## Architecture Review Checklist

Every migrated feature must pass inspection for:
- Cohesive handlers and single-responsibility domain operations
- No duplicate business rules across handlers or jobs
- Explicit error propagation and clear transaction boundaries
- Explicit ownership/lifecycle (especially in Rust) and clean context propagation (especially in Go)
- Zero speculative repositories, wrappers, or unnecessary global state
- High testability using the target framework's native feature test runner and fakes
