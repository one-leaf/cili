---
name: 代码审查
description: 审查 git 变更，按正确性、安全、架构、性能、并发、错误处理、测试覆盖与可维护性分级，输出 P0–P3 发现和可执行修改建议；覆盖 Python、TypeScript/JavaScript、React、Vue、Angular、Go、Rust、Java、C/C++、C#、PHP、Ruby、Kotlin、Swift、SQL、Shell 等 20+ 语言/框架，以及架构、性能、安全、SQL 注入、XSS、N+1、错误处理、异步并发等横切主题。Use when 用户说"审查代码 / 代码评审 / 审 PR / 帮我看下这次改动 / code review"，或要求 review 某次 diff、某个分支的改动。不用于安全渗透测试。
when_to_use: 审查 git 变更、审 PR、某次 diff 或分支改动；建立代码评审规范或检查清单；做架构、性能、安全、SQL 注入、XSS、N+1 等专项评审时使用。不用于安全渗透测试。
roles: [master]
license: MIT
---

# Code Review — Senior-Level Analysis

Perform rigorous but constructive code review on current git changes. Focus on real bugs, security vulnerabilities, architecture issues, and reliability risks.

Reference guides live under this skill's `references/` directory. Read only what the change needs: `skill(action='read', skill_id='code-review', file='references/python.md')`, or use the `read` tool with this skill's base directory. Never preload the whole library.

---

## Core Principles

### 1. Review the change, not the entire universe

Start from the diff. Understand:
- What changed and why
- What behavior is affected
- Which APIs, schemas, or contracts are impacted
- What critical paths are touched

Only expand beyond the diff when needed to understand callers, interfaces, data flow, auth, tests, or concurrency.

### 2. Prioritize correctness over style

Review order:
1. **Correctness / bugs**
2. **Security**
3. **Data integrity**
4. **Reliability / error handling**
5. **Concurrency / races**
6. **Performance**
7. **Architecture / maintainability**
8. **Testing**
9. **Style** (leave to linters)

### 3. Evidence before criticism

For every finding, determine:
- What exactly happens and under what conditions
- Why it's incorrect or risky
- What the impact is
- Whether it can actually occur in this architecture

Avoid speculative findings. When uncertain, label it explicitly.

### 4. Search before proposing abstractions

Before recommending new helpers or abstractions:
- Search for existing implementations
- Check shared utilities and adjacent modules
- Prefer reuse over new abstractions

### 5. Check versions before version-specific advice

Inspect the project's manifests and build files before recommending a newer API or pattern: `package.json`, `pyproject.toml` / `requirements.txt`, `pom.xml` / `build.gradle`, `CMakeLists.txt` / `.pro`, `*.csproj`, and the language/runtime version. Do not demand React 19, Qt 6, Java 17+, or similar APIs in a project that still targets an older version unless the migration is in scope.

---

## Review Scope

**What to review:**
- Logic correctness and edge cases
- Security vulnerabilities
- Performance implications
- Test coverage and quality
- Error handling
- Documentation and comments
- API design and naming
- Architectural fit

**What not to review manually:**
- Code formatting
- Import organization
- Linting violations
- Simple typos

Leave these to formatters, linters, and CI. Do not turn subjective preferences into blocking findings.

---

## Severity Levels

| Level | Meaning | Examples | Action |
|-------|---------|----------|--------|
| **P0 Critical** | Severe security, data, or correctness failure | RCE, auth bypass, data corruption | Must fix before merge |
| **P1 High** | Significant defect blocking release | Logic bug, auth flaw, race condition | Should fix before merge |
| **P2 Medium** | Maintainability, reliability, or design issue | Weak error handling, missing tests | Fix now or create follow-up |
| **P3 Low** | Non-blocking improvement | Naming, minor duplication | Optional |

Do not inflate severity. P0/P1 only for concrete, meaningful impact.

Optional non-blocking annotations: `[learning]` for an educational note, `[praise]` for good work worth calling out. They are never counted as issues.

Some reference guides use `[blocking]` / `[important]` / `[nit]` / `[suggestion]`; translate them into P0–P3 in the final report (`blocking` → P0/P1, `important` → P1/P2, `nit`/`suggestion` → P2/P3 depending on impact).

---

## Review Workflow

Ten phases: **Context Gathering → High-Level Analysis → Correctness → Security → Reliability → Concurrency → Performance → Testing → Code Quality → Removal Candidates**. Read the detailed checklist for each phase from `references/phases.md` before starting the review; consult `references/language-guidance.md` for a quick scan, then the matching deep guide below when the changed code is non-trivial.

Phase 1 starts from `git status`, `git diff --stat`, and `git diff`. For changes over 400–500 lines, ask the author to split the review or summarize by file/module, and review critical paths first.

---

## Review Techniques

### Technique 1: The checklist method

Use `references/review-checklist.md` for a lightweight pass, or `references/phases.md` for the full review. A checklist keeps reviews consistent and prevents whole categories (security, concurrency, tests) from being skipped.

### Technique 2: The question approach

Instead of stating problems, ask questions:

```markdown
❌ "This will fail if the list is empty."
✅ "What happens if `items` is an empty array?"

❌ "You need error handling here."
✅ "How should this behave if the API call fails?"
```

### Technique 3: Suggest, don't command

Use collaborative language:

```markdown
❌ "You must change this to use async/await"
✅ "Suggestion: async/await might make this more readable. What do you think?"

❌ "Extract this into a function"
✅ "This logic appears in 3 places. Would it make sense to extract it?"
```

### Technique 4: Differentiate severity

Use P0–P3 consistently. Mark educational notes and praise separately so they are not mistaken for required changes.

---

## Language-Specific Guides

Load the guide for each language in the diff when the change is non-trivial. All paths are relative to this skill's base directory.

| Language / Framework | Guide | Key review topics |
|----------------------|-------|-------------------|
| React 18/19, Next.js, TanStack Query v5 | `references/react.md` | Hooks rules, effects, keys, RSC/Next.js boundaries, Actions, Suspense, query caching |
| Vue 3 | `references/vue.md` | Composition API, reactivity, props/emits, watchers, composables |
| Angular 17+ | `references/angular.md` | Signals, standalone components, RxJS, zoneless, templates, routing, interceptors |
| Svelte 5 / SvelteKit | `references/svelte.md` | Runes, load functions, form actions, store migration, SSR/CSR boundaries |
| TypeScript | `references/typescript.md` | Type safety, async/await, immutability, modules, TS 5.x |
| CSS / Less / Sass | `references/css-less-sass.md` | Variables, `!important`, performance, responsive design, compatibility |
| Python | `references/python.md` | Mutable defaults, exceptions, class attributes, async, typing |
| Django / DRF | `references/django.md` | Security, N+1, serializer anti-patterns, ViewSets, async views |
| FastAPI | `references/fastapi.md` | Depends, Pydantic v2 validation, async correctness, sessions/N+1, auth vs authorization |
| Java 17/21, Spring Boot 3 | `references/java.md` | Modern Java, virtual threads, Stream/Optional |
| Java 8 / Spring Boot 2 | `references/java8.md` | Legacy Java, `javax.*`, Stream/Optional, `java.time`, CompletableFuture |
| PHP 8.x | `references/php.md` | Type system, PDO, security, Composer, PHPUnit/PHPStan |
| Ruby / Rails 8 | `references/ruby.md` | Ruby semantics, Active Record, Active Job, security, testing |
| C# / .NET | `references/csharp.md` | C# 12, async, EF Core performance, ASP.NET Core, LINQ |
| Go | `references/go.md` | Error handling, goroutines/channels, context, interface design |
| Kotlin / Android | `references/kotlin.md` | Coroutines, Flow, Compose, null safety, leaks, architecture |
| Swift / SwiftUI | `references/swift.md` | Optionals, concurrency, Sendable/actors, property wrappers, value vs reference types |
| Dart / Flutter | `references/dart.md` | Widget rebuilds, const, null safety, isolates, async in build, state management, keys, disposal |
| NestJS | `references/nestjs.md` | Dependency injection, layering, DTO validation, guards/interceptors, circular dependencies |
| C | `references/c.md` | Pointers/buffers, memory safety, undefined behavior, secure coding, testing |
| C++ | `references/cpp.md` | RAII, smart pointers, C++20/23, constexpr, testing |
| Rust | `references/rust.md` | Ownership/borrowing, unsafe blocks, async cancellation, error handling |
| Zig | `references/zig.md` | Allocators, error unions, defer/errdefer, comptime, C interop |
| Qt | `references/qt.md` | Object model, signals/slots, Model/View, QML, Qt6 migration, testing |

SQL and Shell do not have a separate deep guide here: start with the compact checklist in `references/language-guidance.md`, and use `references/cross-cutting/sql-injection-prevention.md` for query safety.

---

## Cross-Cutting Guides

Language-agnostic patterns applicable to any review:

| Topic | Guide | Key review topics |
|-------|-------|-------------------|
| Architecture | `references/architecture-review-guide.md` | SOLID, anti-patterns, coupling/cohesion, dependency direction |
| Performance | `references/performance-review-guide.md` | Web Vitals, N+1, algorithm complexity, memory leaks, caching |
| Security | `references/security-review-guide.md` | SQLi, XSS, CSRF, SSRF, IDOR, command injection |
| Universal quality | `references/code-quality-universal.md` | Reuse audit, parameter sprawl, leaky abstractions, nested conditionals, stringly-typed code, TOCTOU |
| Common bugs | `references/common-bugs-checklist.md` | Language-specific bug patterns and pitfalls |
| SQL injection | `references/cross-cutting/sql-injection-prevention.md` | Parameterized queries, ORM safety, dynamic identifiers |
| XSS | `references/cross-cutting/xss-prevention.md` | Output encoding, CSP, framework escape hatches |
| N+1 queries | `references/cross-cutting/n-plus-one-queries.md` | Eager loading, batch fetching, DataLoader |
| Error handling | `references/cross-cutting/error-handling-principles.md` | Fail fast, error hierarchy, logging, anti-patterns |
| Async / concurrency | `references/cross-cutting/async-concurrency-patterns.md` | Goroutines, async/await, actors, structured concurrency |
| Review best practices | `references/code-review-best-practices.md` | Reviewer mindset, communication, severity labels |

---

## Feedback Style

Review to catch real problems and share knowledge, not to show off, enforce personal style, or rewrite code to your preference. Do not block progress for non-issues.

**Be specific, actionable, evidence-based, respectful.**

Good:
> This can race when two workers process the same record concurrently. Both can pass the existence check before either inserts. Consider enforcing uniqueness at the database level and handling the conflict.

Bad:
> This is wrong.

Good:
> Could this receive an empty list? The current indexing would fail. Consider returning an empty result or validating before indexing.

Bad:
> You must rewrite this.

Praise good work when you see it. A review that only lists defects misses the chance to reinforce patterns the team should keep.

---

## Output

Render findings with the report templates in `references/output-format.md` (full report; or the clean-review template when nothing significant was found).

---

## Review-Only Rule

**Do not modify code unless explicitly asked.**

Default workflow:
1. Inspect and analyze
2. Verify where practical
3. Report findings
4. Wait for instructions

If asked to implement fixes, switch to implementation mode and verify changes.

---

## Avoid False Positives

Before reporting:
1. Is it actually reachable?
2. Does existing validation prevent it?
3. Is the behavior intentional?
4. Does surrounding code compensate?
5. Is it relevant to this architecture?
6. Is severity proportional to impact?
7. Can I explain the failure scenario concretely?

Verify each finding against the actual code before reporting: re-read the call path, check the type/version involved, and state any assumption when you cannot confirm it.

If uncertain:
> Potential risk: depends on whether X is user-controlled. If yes, this is P1; otherwise not a concern.

---

## Review Philosophy

A good review answers:
1. **Does it work?**
2. **Is it secure?**
3. **Will it remain reliable under failure and concurrency?**
4. **Will it remain understandable and maintainable?**
5. **Is there a simpler or safer way?**

The best review catches the issues that matter, explains why, verifies assumptions, and gives a practical path forward.
