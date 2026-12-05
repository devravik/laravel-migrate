That changes the architecture significantly. You are not building a migration service that users upload projects to. You are building a **local, agentic migration toolkit for Claude Code** that operates directly inside the developer's existing Laravel project.

The intended experience should be:

1. Open a terminal in an existing Laravel PHP project.
2. Start Claude Code.
3. Invoke `/laravel-migrate:audit`.
4. Review the migration plan for Go or Rust.
5. Invoke the migration command.
6. Claude Code creates or uses the target application, implements the migration, runs tests and fixes discrepancies.
7. Invoke verification until the target passes the required parity checks.
8. Deploy the resulting application independently of the original PHP application.

The final deliverable is a real, deployable Laravel Go or Laravel Rust application, not a collection of translated code snippets.

**The most important design decision:** Claude Code should orchestrate the work, but the migration toolkit must provide deterministic engineering infrastructure. We should not rely on Claude remembering every source file, manually comparing database records or improvising the migration process.

# **1. Build a Claude Code plugin, containing multiple skills**

I would choose a plugin rather than distributing one standalone skill.

Claude Code plugins can package skills, subagents, hooks and supporting scripts together. Skills provide the slash commands; subagents handle specialized work; hooks enforce deterministic checks. This matches the requirements much better than one large `SKILL.md`.&#x20;

[image](https://www.google.com/s2/favicons?domain=https://github.com\&sz=32)

GitHub+2



The user-facing interface remains exactly the six commands we discussed:

```
/laravel-migrate:audit

/laravel-migrate:plan --target=go
/laravel-migrate:plan --target=rust

/laravel-migrate:migrate --target=go
/laravel-migrate:migrate --target=rust

/laravel-migrate:verify
```

The plugin name provides the `laravel-migrate` namespace.

## **Plugin structure**

```
laravel-migrate/
│
├── .claude-plugin/
│   └── plugin.json
│
├── skills/
│   ├── audit/
│   │   └── SKILL.md
│   │
│   ├── plan/
│   │   ├── SKILL.md
│   │   └── references/
│   │       ├── go-capabilities.md
│   │       └── rust-capabilities.md
│   │
│   ├── migrate/
│   │   └── SKILL.md
│   │
│   └── verify/
│       └── SKILL.md
│
├── agents/
│   ├── laravel-auditor.md
│   ├── database-analyst.md
│   ├── behaviour-analyst.md
│   ├── go-migration-engineer.md
│   ├── rust-migration-engineer.md
│   ├── test-engineer.md
│   └── parity-reviewer.md
│
├── scripts/
│   ├── detect-project.sh
│   ├── inspect-environment.sh
│   ├── snapshot-database.sh
│   ├── compare-database.py
│   ├── capture-http.sh
│   ├── replay-tests.sh
│   └── verify-deployment.sh
│
├── engine/
│   ├── contracts/
│   ├── database/
│   ├── capture/
│   ├── replay/
│   └── reporting/
│
├── hooks/
│   └── hooks.json
│
├── references/
│   ├── architecture.md
│   ├── behavioural-equivalence.md
│   ├── database-equivalence.md
│   ├── migration-safety.md
│   └── deployment-parity.md
│
└── README.md
```

The important distinction:

- **Skills:** Tell Claude what operation to perform.
- **Agents:** Divide complex investigation and implementation into specialist tasks.
- **Scripts:** Perform repeatable operations that should not depend on LLM judgement.
- **Hooks:** Enforce safety rules and verification requirements.
- **Engine:** Stores contracts and executes deterministic capture, replay and comparison.

I would avoid making the plugin depend on a permanently running external server. It should work locally inside a project directory, using the developer's installed PHP, Composer, database tools, Go/Rust toolchains and Claude Code.

# **2. How it should behave inside a real project**

Suppose your existing folder looks like this:

```
workspace/
└── my-laravel-app/
    ├── app/
    ├── bootstrap/
    ├── config/
    ├── database/
    ├── public/
    ├── resources/
    ├── routes/
    ├── tests/
    ├── composer.json
    └── artisan
```

You open Claude Code inside `my-laravel-app` and execute:

```
/laravel-migrate:audit
```

The plugin detects:

- Existing Laravel application.
- Laravel and PHP versions.
- Installed packages.
- Database connection and schema.
- Frontend architecture.
- Existing tests.
- Environment dependencies.
- Available runtime and build tools.

It creates a migration workspace without modifying production code.

Then:

```
/laravel-migrate:plan --target=rust
```

The plugin checks whether a target application already exists.

There are two possible cases:

**Case A: No target application exists**

The plugin prepares a separate destination.

```
workspace/
├── my-laravel-app/
└── my-laravel-app-rust/
```

During migration, it initializes the target using the actual Laravel Rust framework conventions and generates the required application structure.

**Case B: Target application already exists**

The plugin inspects and reuses the existing destination.

```
workspace/
├── my-laravel-app/
└── my-laravel-app-rust/
    ├── existing source files
    └── existing configuration
```

It audits the target, maps existing functionality and identifies missing or conflicting implementations. It must not blindly regenerate or overwrite existing work.

My recommended default is a sibling directory, not a nested directory inside the PHP application. The source application remains independently deployable and recoverable.

The plan should record the exact destination path and proposed changes before implementation begins.

# **3. End-to-end workflow**

This is how I would make the plugin operate.

1. **Audit source application**

   Inspect PHP source, Laravel runtime, database, packages, tests and deployment configuration.

   Output: `.laravel-migrate/audit/`
2. **Capture production behaviour safely**

   Discover existing tests and generate representative scenarios. Capture requests, responses, database state transitions and side effects in a controlled environment.

   Output: `.laravel-migrate/contracts/`
3. **Plan target architecture**

   Select Go or Rust, inspect framework capabilities, resolve package replacements and produce an implementation dependency graph.

   Output: `.laravel-migrate/plans/`
4. **Prepare target application**

   Detect an existing target or initialize a new application. Configure the framework, database connection, environment and build tools.
5. **Migrate incrementally**

   Implement complete application features, not isolated files. Compile, test and verify each completed unit.
6. **Differential verification**

   Replay the original application scenarios against the target and compare responses, database changes, side effects and workflows.
7. **Prepare deployment**

   Generate deployment configuration, environment documentation, worker and scheduler instructions, health checks and rollback procedures.
8. **Final parity report**

   Report verified features, unresolved differences, untested behaviour and deployment readiness.

# **4. Production database strategy**

This deserves its own rule because your requirement is to replace an existing production application without changing its business behaviour or losing data.

I recommend **database continuity as the default strategy**.

If the PHP application currently uses PostgreSQL and its existing schema, the Go or Rust application should initially use that same PostgreSQL database and schema.

That means:

- Do not automatically redesign tables.
- Do not rename columns just to suit the target ORM.
- Do not drop or recreate production tables.
- Preserve existing primary keys and foreign keys.
- Preserve decimal precision, timestamps and nullable behaviour.
- Preserve existing database triggers and constraints.
- Preserve transaction semantics.
- Preserve existing records without requiring a data conversion.

**Production cutover**

**Existing production database**

Existing schema and application data

**PHP application**

Current

**Go / Rust application**

Replacement

Both implementations are tested against isolated database clones before production cutover. Production writes should not be duplicated during testing.

There is an important deployment distinction:

**Verification environment:** Restore the same baseline into two independent databases and replay the same actions.

**Production environment:** Switch traffic to the new application using the existing production database. Do not run both applications as independent writers unless you have specifically engineered safe dual-write semantics.

For a safe cutover, the plugin should prepare:

1. Database backup and restore validation.
2. A maintenance or write-freeze procedure.
3. A final consistency check.
4. Application switch.
5. Smoke tests against production.
6. Rollback to the PHP application if checks fail.

The old PHP application should remain deployable until the new application has been accepted.

# **5. Deployment must be part of the migration**

A successful migration is not just a source-code directory.

The plugin should prepare everything required to run the target independently:

```
my-laravel-app-rust/
├── application source
├── configuration
├── database/
├── resources/
├── tests/
├── deployment/
│   ├── Dockerfile
│   ├── docker-compose.yml
│   ├── production.env.example
│   ├── service/
│   ├── workers/
│   ├── scheduler/
│   ├── health-checks/
│   └── rollback.md
├── README.md
└── .env.example
```

The actual files should be generated according to the target framework and deployment environment.

It must account for:

- HTTP server.
- Database connections and pooling.
- Queue workers.
- Scheduled jobs.
- Cache and Redis.
- File storage.
- Email and notifications.
- Webhooks.
- Logging and monitoring.
- Graceful shutdown.
- Process supervision.
- Secrets and environment variables.
- Database backup and recovery.

It should also verify that the target does not accidentally depend on PHP or Composer at runtime unless that dependency is intentionally retained.

# **6. How to prevent Claude from making unsafe assumptions**

I would define non-negotiable rules in the plugin.

| Rule                                                        | Enforcement                      |
| ----------------------------------------------------------- | -------------------------------- |
| Never modify source PHP files during migration              | Separate source and target paths |
| Never write to production DB during audit or verification   | Environment guard                |
| Never drop production data or tables automatically          | Destructive-operation guard      |
| Never claim a feature is migrated without evidence          | Contract status requirement      |
| Never skip a failed verification silently                   | Blocking verification status     |
| Never replace unsupported packages with guessed equivalents | Capability registry              |
| Never overwrite existing target work without review         | Change detection                 |
| Never deploy without explicit approval                      | Deployment confirmation          |
| Never mark complete with unverified critical workflows      | Final parity gate                |

The plugin should be able to continue working across multiple Claude Code sessions. It must store progress in files, not depend on conversation history.

For example:

```
.laravel-migrate/
├── state.json
├── source-fingerprint.json
├── audit/
├── contracts/
├── plans/
│   ├── go/
│   └── rust/
├── progress/
├── verification/
├── deployment/
└── reports/
```

If you stop Claude Code halfway through, you should be able to reopen it tomorrow and continue without repeating the audit or losing the migration decisions.

# **7. What I would build first**

I would divide implementation into three milestones.

| Milestone | Deliverable                                                                               |
| --------- | ----------------------------------------------------------------------------------------- |
| M1        | Claude Code plugin skeleton, project detection, source audit and persistent state         |
| M2        | Behaviour capture, database snapshots, action contracts and differential verification     |
| M3        | Target initialization, Go/Rust planning, incremental migration and deployment preparation |

**M2 is especially important.** If the plugin cannot reliably capture and compare the original application's behaviour, generating the new application is premature.

## **Final architectural decision**

I would define the product as:

# **Laravel Migrate**

Claude Code plugin

**Local, agentic Laravel application migration toolkit**

Input: Existing Laravel PHP application.

Target: Laravel Go or Laravel Rust application.

Execution: Claude Code skills, specialist agents and deterministic scripts.

Verification: Behavioural, database, workflow and deployment parity.

Output: A separately deployable target application with a traceable migration report.

One thing we must not promise is mathematically perfect equivalence for every possible execution. That cannot be established by a finite set of tests. What we can engineer is rigorous, evidence-backed parity across discovered features, captured behaviour, representative workflows, security boundaries and database state transitions.

**I would freeze this architecture before writing the plugin.** The first implementation should be the local project orchestrator and behaviour capture/verification engine-not the Go or Rust generator.



# **Revised architecture: Laravel Migrate - framework-native, agent-guided migration**

The architecture should use **Laravel Go and Laravel Rust's own agent instructions, built-in skills, framework documentation and project conventions as the authority for target implementation**.

This is an important improvement over the previous design.

We should not build a generic PHP-to-Go/Rust code generator and then try to make its output resemble Laravel Go or Laravel Rust. Instead, Claude Code should first understand how the official target framework expects applications to be built, then use those instructions throughout migration.

The target framework's own engineering guidance should take precedence over generic migration templates.

I checked the official Laravel Go and Rust agent instructions. Both explicitly tell coding agents to:

- Read the installed framework's version-matched documentation first.
- Load the relevant built-in framework skills.
- Inspect sibling files and follow existing application patterns.
- Keep handlers resource-oriented and lean.
- Write idiomatic Go or Rust rather than translating PHP syntax.
- Prefer clear, cohesive functions and shallow structures.
- Avoid speculative abstraction layers.
- Write real feature tests using framework-provided testing utilities.
- Run the framework's prescribed formatters, linters, type checks and tests.&#x20;

  [image](https://www.google.com/s2/favicons?domain=https://github.com\&sz=32)

  GitHub+1



This should become a mandatory part of our migration process, not an optional reference.

## **1. Framework guidance must be dynamically discovered**

Do not hardcode today's framework APIs, directory layouts or instructions into the plugin.

When the migration starts, Claude should inspect the target environment and discover the actual installed version.

**Framework intelligence bootstrap**

**Step 1 - Detect target**

Laravel Go or Laravel Rust; existing project or new project.

**Step 2 - Initialize or inspect target**

Use the official Laravel CLI and preserve existing project files.

**Step 3 - Read AGENTS.md**

Load the target's own agent instructions and project conventions.

**Step 4 - Discover built-in skills**

Load relevant skills from the target project's `.agents/skills/` directory.

**Step 5 - Read exact version documentation**

Use the documentation locations and APIs specified by the framework's own skills.

**Step 6 - Build target capability profile**

Record verified APIs, supported features, limitations, coding rules, commands and testing conventions.

The resulting capability profile should be persisted:

```
.laravel-migrate/
└── framework-intelligence/
    ├── go/
    │   ├── version.json
    │   ├── agents-instructions.md
    │   ├── skills-index.json
    │   ├── api-capabilities.json
    │   ├── documentation-index.json
    │   └── conventions.md
    └── rust/
        ├── version.json
        ├── agents-instructions.md
        ├── skills-index.json
        ├── api-capabilities.json
        ├── documentation-index.json
        └── conventions.md
```

These are local snapshots and indexes, not substitutes for the actual documentation. If the framework version changes, the plugin must refresh them.

## **2. Follow the native conventions of each framework**

The two target adapters must not force the same application architecture onto both languages.

They share migration contracts and verification infrastructure, but their generated applications should follow their own framework conventions.

### **Laravel Go**

[Open Source Symbolism: Exploring the Stories Behind Project Mascots and Logos](https://images.openai.com/static-rsc-4/P8j3pmjZ4_ubYvtsDkGxD-OJviz3zwWNZ6OKkhCV07lIukwEI6vnhP5iK_Y6fpkLV_jIMUQFyOV1MfUbRAkx5rMsvCNxKHTWsy2ztGFou8y7bvrIlnCyO8baP4SBAKlOYZFzkWuKNLfb9EYfuICAhGmyOpt1f07o_lVLCyj3q8s?purpose=inline)

**Laravel Go**

Official framework · Go · net/http · goroutines

[Official AGENTS.md](https://github.com/laravel/go/blob/0.x/AGENTS.md?utm_source=chatgpt.com)

The plugin should follow the actual application structure:

```
my-app-go/
├── bootstrap/
│   └── app.go
├── routes/
│   ├── web.go
│   └── api.go
├── handlers/
├── models/
├── services/
├── commands/
├── jobs/
├── events/
├── listeners/
├── database/
│   ├── migrations/
│   ├── seeders/
│   └── factories/
├── resources/
│   └── js/pages/
└── tests/
    └── feature/
```

Important framework-specific practices:

- Use resource-oriented handler packages.
- Keep handlers lean.
- Use `services.New` and `services.From(ctx)` for the framework's service pattern where appropriate.
- Keep model authorization policies alongside models or in the project's established `policies/` directory.
- Use framework validation APIs rather than hand-written request parsing.
- Use the framework's queue and mail testing fakes.
- Use its feature-testing client.

Required validation commands:

```
go test ./...
go vet ./...
gofmt -w .
npm run types:check
npm run check
npm run build
```

The exact commands should be confirmed against the initialized application's own instructions.

### **Laravel Rust**

[GitHub - ImplFerris/LearnRust: Rust Learning Resources](https://images.openai.com/static-rsc-4/AAQezU6cmPhXdEmGz8FMX_mwXERCgDpOUm14t7wmIlEJXa2zTLmISZMQ9hLrS8fYxDHct6Kqq8O0sRZTB8kgDENuypnVugSpGglePSvyxip7v0OlFz0j5BW9oV7rWhonKqkPqbyF9KLqUIYk7Bl9qdJRCWt54bTM9hpzgghVz3Q?purpose=inline)

**Laravel Rust**

Official framework · Rust · Axum · Tokio

[Official AGENTS.md](https://github.com/laravel/rust/blob/0.x/AGENTS.md?utm_source=chatgpt.com)

The plugin should follow its different project structure:

```
my-app-rust/
├── src/
│   ├── app.rs
│   ├── routes/
│   ├── http/
│   │   ├── handlers/
│   │   └── middleware/
│   ├── models/
│   ├── config/
│   ├── console/
│   ├── events/
│   └── listeners/
├── database/
│   └── migrations/
├── resources/
│   └── js/pages/
└── tests/
```

Important framework-specific practices:

- Use `Application::configure()` and the established application bootstrap.
- Organize resource handlers around standard CRUD actions.
- Use typed request validation.
- Use the framework's model, relationship and authorization facilities.
- Keep model factories and policies with models where the framework convention calls for it.
- Prefer cohesive functions and idiomatic Rust.
- Avoid speculative repositories and unnecessary abstraction wrappers.
- Use `#[laravel::test]` and subsystem fakes.

Required validation commands:

```
cargo test
cargo clippy --all-targets
cargo fmt
npm run types:check
npm run check
npm run build
```

Again, use the installed project's actual instructions as the final authority.

These structures and commands come from the respective official agent instruction files.&#x20;

[image](https://www.google.com/s2/favicons?domain=https://github.com\&sz=32)

GitHub+1



**Critical:** Laravel Go and Laravel Rust are not just two output syntaxes for the same generated architecture. They have different framework APIs and different idiomatic patterns. The migration engine must preserve behaviour while allowing each target to express it natively.

## **3. Built-in framework skills should be loaded per migration feature**

The official target projects ship with specialized skills under `.agents/skills/`. The migration plugin should discover and use them rather than duplicate their documentation.

| Migration area        | Laravel Go skill          | Laravel Rust skill          |
| --------------------- | ------------------------- | --------------------------- |
| Application structure | `writing-laravel-go-apps` | `writing-laravel-rust-apps` |
| Models and database   | `database-and-models`     | `database-and-models`       |
| Validation            | `validation-and-input`    | `validation-and-input`      |
| Authentication        | `auth-and-authorization`  | `auth-and-authorization`    |
| Jobs and events       | `queues-and-workflows`    | `queues-and-workflows`      |
| Testing               | `testing-laravel-go-apps` | `testing-laravel-rust-apps` |
| Frontend              | `inertia-frontend`        | `inertia-frontend`          |

The plugin should:

1. Read the skill index.
2. Match migration features to relevant target skills.
3. Read the full `SKILL.md` before implementing that feature.
4. Follow references and examples linked by that skill.
5. Re-read documentation when encountering an API not covered by the skill.
6. Run the prescribed tests and checks.

It must not assume a skill's contents are identical across languages or versions.

The official Rust instructions explicitly warn against guessing Rust APIs from Laravel PHP or other Rust frameworks. The Go instructions give the same warning for Go.&#x20;

[image](https://www.google.com/s2/favicons?domain=https://github.com\&sz=32)

GitHub+1



# **4. Apply SOLID without fighting Laravel's design**

I would introduce a dedicated architecture policy called **Pragmatic SOLID**.

The goal is maintainable, testable code, not forcing every PHP class into an artificial interface or creating a repository layer for every database model.

The framework's own conventions take precedence over generic design patterns.

| Principle             | How the migration should apply it                                                                  |
| --------------------- | -------------------------------------------------------------------------------------------------- |
| Single Responsibility | Each handler, service, model and job has a cohesive responsibility                                 |
| Open/Closed           | Extend business behaviour through focused components rather than modifying unrelated functionality |
| Liskov Substitution   | Implementations of shared contracts must preserve expected behaviour                               |
| Interface Segregation | Use small interfaces when multiple implementations or test seams genuinely need them               |
| Dependency Inversion  | Keep business-critical logic independent of external integrations where useful                     |

### **Example: payment processing**

The PHP application may have payment logic inside a large controller.

A bad migration would reproduce the same giant controller in Go or Rust.

A better migration separates:

```
HTTP handler
    |
    v
Order operation
    |
    v
Payment integration
    |
    v
Database transaction
    |
    v
Event / job dispatch
```

But the implementation should differ by framework.

**Go:** use straightforward packages, focused functions and the framework's service context pattern. Introduce interfaces where they provide useful boundaries, such as a payment gateway that needs multiple implementations.

**Rust:** use concrete types, ownership, traits where polymorphism is useful, and explicit error handling. Do not introduce dynamic dispatch or repository traits everywhere simply to imitate PHP interfaces.

### **Architecture review rules**

Every generated feature should be checked for:

- Cohesion and single responsibility.
- Unnecessary coupling.
- Dependency direction.
- Error propagation.
- Transaction boundaries.
- Explicit ownership and lifecycle.
- Testability.
- Avoidance of duplicate business rules.
- No speculative abstraction.
- No unnecessary global state.

The Rust AGENTS instructions specifically favor shallow structure and warn against speculative repositories or abstract wrappers. The Go instructions also favor clear, direct code over unnecessary layers.&#x20;

[image](https://www.google.com/s2/favicons?domain=https://github.com\&sz=32)

GitHub+1



This is how we should interpret SOLID: **apply its principles to improve the code, not as a mandatory class/interface count.**

# **5. New migration process: plan around framework-native implementation**

The migration planner should now have two independent stages.

**Stage A - Source understanding**

Understand what the PHP application does, including:

- Business workflows.
- Database behaviour.
- API contracts.
- Authorization.
- External integrations.
- Existing frontend.
- Tests and operational behaviour.

**Stage B - Target-native design**

For each source feature, Claude must consult the target framework's own skills and documentation and design an idiomatic implementation.

For example:

**Source feature: Create order**

**PHP source**

Controller, Eloquent model, transaction, event and job

**Go design**

Resource handler, model, service operation, transaction and framework event/job APIs.

**Rust design**

Resource handler, typed input, model, focused operation and framework event/job APIs.

**Shared behavioural contract**

Same authorization, validation, persisted data, transaction outcome, HTTP response and side effects.

The target-native design should be reviewed before code generation.

A migration plan should therefore contain:

```
feature: create_order

source:
  files:
    - app/Http/Controllers/OrderController.php
    - app/Models/Order.php
    - app/Services/OrderService.php

behaviour_contract:
  id: order.create.v1
  required_checks:
    - response_parity
    - validation_parity
    - authorization_parity
    - database_delta_parity
    - transaction_parity
    - event_parity

target:
  framework: laravel-rust
  framework_version: detected-version

native_guidance:
  skills:
    - writing-laravel-rust-apps
    - database-and-models
    - validation-and-input
    - queues-and-workflows
    - testing-laravel-rust-apps

implementation:
  status: planned
  design_review: pending
  tests: pending
```

The actual framework version and skill references must be populated from the target project, not hardcoded.

# **6. Use specialist agents, but make one agent responsible for architectural consistency**

I would revise the plugin's agent structure as follows:

**Migration Orchestrator**

Owns workflow, checkpoints, dependencies and final acceptance

**Source agents**

- Laravel auditor
- Database analyst
- Behaviour analyst
- Package analyst

**Target agents**

- Go framework specialist
- Rust framework specialist
- Architecture reviewer
- Integration engineer

**Verification agents**

- Feature test engineer
- Database parity reviewer
- Security reviewer
- Deployment reviewer

The orchestrator should own all migration decisions and the shared state. Specialist agents should not independently invent contracts or change architecture.

For example:

- The database analyst identifies the exact PHP database behaviour.
- The Rust specialist reads Rust documentation and designs the Rust implementation.
- The test engineer writes tests using the Rust framework's actual testing facilities.
- The parity reviewer checks results against the source contract.

This division avoids conflicting implementations and reduces repeated context loading.

# **7. Revised plugin structure**

I would organize the plugin around the migration lifecycle and keep framework-specific knowledge separate.

```
laravel-migrate/
│
├── .claude-plugin/
│   └── plugin.json
│
├── skills/
│   ├── audit/
│   │   └── SKILL.md
│   ├── plan/
│   │   └── SKILL.md
│   ├── migrate/
│   │   └── SKILL.md
│   └── verify/
│       └── SKILL.md
│
├── agents/
│   ├── migration-orchestrator.md
│   ├── laravel-source-analyst.md
│   ├── database-analyst.md
│   ├── behaviour-analyst.md
│   ├── package-compatibility-analyst.md
│   ├── laravel-go-specialist.md
│   ├── laravel-rust-specialist.md
│   ├── architecture-reviewer.md
│   ├── test-engineer.md
│   ├── parity-reviewer.md
│   └── deployment-reviewer.md
│
├── engine/
│   ├── project-discovery/
│   ├── framework-intelligence/
│   ├── source-analysis/
│   ├── behaviour-capture/
│   ├── contract-store/
│   ├── database-comparator/
│   ├── migration-planner/
│   ├── checkpoint-manager/
│   └── differential-runner/
│
├── targets/
│   ├── go/
│   │   ├── discovery.md
│   │   ├── architecture-rules.md
│   │   └── verification.md
│   └── rust/
│       ├── discovery.md
│       ├── architecture-rules.md
│       └── verification.md
│
├── scripts/
│   ├── detect-target.sh
│   ├── inspect-framework.sh
│   ├── capture-database.py
│   ├── compare-database.py
│   ├── replay-contracts.py
│   └── verify-build.sh
│
├── hooks/
│   ├── hooks.json
│   └── scripts/
│
├── references/
│   ├── behavioural-equivalence.md
│   ├── database-equivalence.md
│   ├── pragmatic-solid.md
│   ├── security-rules.md
│   └── deployment-requirements.md
│
└── README.md
```

The target framework's actual skills and documentation should remain in the target application. The plugin discovers and reads them; it should not copy or maintain competing versions of those instructions.

# **8. Mandatory quality gates**

Every migrated feature must pass these stages:

| Gate                 | Requirement                                           |
| -------------------- | ----------------------------------------------------- |
| Framework compliance | Uses documented APIs for the installed target version |
| Native architecture  | Follows the target's directory and coding conventions |
| SOLID review         | No unnecessary coupling or speculative abstraction    |
| Compilation          | Target builds successfully                            |
| Formatting           | Official formatter passes                             |
| Static analysis      | Framework-recommended checks pass                     |
| Feature tests        | Tests use native framework test facilities            |
| Behaviour parity     | Output matches source contracts                       |
| Database parity      | Persisted state matches source behaviour              |
| Security parity      | Authorization and tenant isolation are preserved      |
| Workflow parity      | Multi-action scenarios pass                           |
| Deployment readiness | Production configuration and operational checks pass  |

A feature must not be marked complete merely because its code compiles.

The verification report should distinguish:

- `verified`
- `partially_verified`
- `unverified`
- `blocked`
- `failed`

The final application should also contain tests that future developers can run without the migration plugin.

# **9. Account for framework maturity and version changes**

Laravel Go and Laravel Rust are currently in beta according to their December 2026 announcements. Their APIs, capabilities and documentation may evolve.&#x20;

[image](https://www.google.com/s2/favicons?domain=https://laravel.com\&sz=32)

Laravel Blog+1



This makes version-aware documentation discovery particularly important.

The plugin should:

- Detect and record the exact framework version.
- Pin target dependencies and lockfiles.
- Avoid relying on undocumented APIs.
- Verify generated code against the installed version.
- Record unsupported or unstable framework features.
- Re-run compatibility checks when dependencies change.
- Never silently fall back to APIs from another framework version.

Useful official references:

- [Laravel Go repository](https://github.com/laravel/go?utm_source=chatgpt.com)
- [Laravel Rust repository](https://github.com/laravel/rust?utm_source=chatgpt.com)
- [Laravel Go introduction](https://laravel.com/blog/introducing-laravel-for-go?utm_source=chatgpt.com)
- [Laravel Rust introduction](https://laravel.com/blog/introducing-laravel-for-rust?utm_source=chatgpt.com)

# **10. Revised implementation priorities**

I would change the development order to this:

1. **M1 - Claude Code plugin foundation**

   Build the plugin, commands, orchestrator, persistent state, source detection and target project detection.
2. **M2 - Framework intelligence**

   Build automatic discovery of `AGENTS.md`, `.agents/skills/`, framework versions, exact documentation and target conventions. Test this against both official frameworks.
3. **M3 - Behaviour capture and verification**

   Build action contracts, database snapshots, deterministic replay, response comparison and workflow verification.
4. **M4 - Go migration adapter**

   Build native Go planning and implementation using Laravel Go's instructions, skills and documentation.
5. **M5 - Rust migration adapter**

   Build native Rust planning and implementation using Laravel Rust's instructions, skills and documentation.
6. **M6 - Architecture and production readiness**

   Add automated code review, security checks, performance tests, deployment generation and cutover procedures.

## **My final recommendation**

There should be three independent sources of truth:

1. **Original PHP application:** What the application must continue to do.
2. **Official target framework instructions:** How the new application must be implemented.
3. **Behavioural contracts and verification:** Evidence that the new implementation actually preserves the original behaviour.

The migration plugin connects these three.

This also means the Go and Rust adapters should never be generic code generators. They should act as framework-aware engineering agents that read the actual target project's instructions before making implementation decisions.

**The first concrete development task should be M1 + M2: build a Claude Code plugin that can inspect an existing Laravel project, initialize or inspect a Laravel Go/Rust target, read its actual agent instructions and skills, and produce a framework-specific architecture report.** No application code migration yet. This validates the most important foundation before we build the migration engine.

The developer should launch Claude Code from a **workspace directory containing the existing Laravel PHP application**, not necessarily from inside the PHP application itself.

The plugin should support two scenarios automatically.

## **1. Developer has only the existing Laravel application**

They have:

```
workspace/
└── my-laravel-app/
    ├── app/
    ├── routes/
    ├── database/
    ├── composer.json
    └── ...
```

They open Claude Code:

```
cd workspace
claude
```

Then run:

```
/laravel-migrate:audit
/laravel-migrate:plan --target=go
/laravel-migrate:migrate --target=go
/laravel-migrate:verify
```

The plugin detects the PHP application and creates the Go application alongside it:

```
workspace/
├── my-laravel-app/
├── my-laravel-app-go/
└── .laravel-migrate/
```

For Rust, it creates `my-laravel-app-rust`.

## **2. Developer has already created the target application**

They have:

```
workspace/
├── my-laravel-app/
│   ├── app/
│   ├── routes/
│   └── composer.json
│
└── my-laravel-app-go/
    ├── bootstrap/
    ├── handlers/
    ├── models/
    └── go.mod
```

They again open Claude Code from the workspace root:

```
cd workspace
claude
```

Then:

```
/laravel-migrate:audit
/laravel-migrate:plan --target=go
/laravel-migrate:migrate --target=go
/laravel-migrate:verify
```

This time, the plugin detects both applications.

It must:

- Identify the PHP application as the source.
- Identify the existing Go application as the target.
- Inspect the target's framework version and existing implementation.
- Read its `AGENTS.md`, framework skills and documentation.
- Reuse existing code wherever appropriate.
- Identify incomplete or incompatible implementations.
- Extend the target without unnecessarily replacing existing work.

The same applies to Laravel Rust.

## **3. Automatic project detection**

This should be a core feature, not something developers have to configure manually.

**Workspace discovery**

**Claude Code starts in workspace/**

Inspect immediate directories and project structures

**Find Laravel PHP source**

Required

Identify composer.json, Laravel structure, routes, models and framework version.

**Find Laravel Go / Rust target**

Inspect sibling directories for official framework signatures, manifests and instructions.

**Target exists**

Reuse

Inspect and continue with the existing target.

**Target missing**

Initialize

Create a new target using the official setup process.

**Build migration workspace and begin migration**

Persist source, target, framework intelligence, contracts and progress.

## **4. One important detection rule**

The plugin should not assume that every Go or Rust folder is a Laravel Go or Laravel Rust application.

It should verify:

- Official framework identity.
- Framework version.
- Project structure.
- Dependency manifests.
- Agent instructions and installed skills.

If multiple PHP applications or multiple possible targets exist, ask the developer to select the correct directories rather than guessing.

## **5. Recommended command experience**

Keep the normal workflow short:

| Command                                  | Responsibility                                       |
| ---------------------------------------- | ---------------------------------------------------- |
| `/laravel-migrate:audit`                 | Discover source and target, inspect source behaviour |
| `/laravel-migrate:plan --target=go`      | Create Go migration plan                             |
| `/laravel-migrate:plan --target=rust`    | Create Rust migration plan                           |
| `/laravel-migrate:migrate --target=go`   | Build or extend Go application                       |
| `/laravel-migrate:migrate --target=rust` | Build or extend Rust application                     |
| `/laravel-migrate:verify`                | Verify source-target parity                          |

The audit should save the detected paths in `.laravel-migrate/state.json`, so subsequent commands use the same source and target without asking again.

**My recommendation:** Make workspace-root execution the primary supported experience. The developer should only need to choose Go or Rust. Project discovery, target initialization, framework instruction loading and migration-state management should be handled by the plugin.