---
name: performance-review
description: Performance analysis at design time. Trigger automatically when designing data models, queries, APIs, background jobs or system flows (feature-workflow gate 2d), to detect performance problems before they are built and to name the deterministic check the plan should add. Also invoke explicitly with "is this fast enough?", "will this scale?", "review this design for performance", or "check for N+1". Finished code is not reviewed here: the repo's Verification checks cover it.
---

# /performance-review

Performance analysis at design time. Catching a bad query plan in a design costs nothing; fixing it in production costs data, time, and users.

Finished code gets no AI performance review: the repo's `## Verification` checks (an N+1 detector, query-count assertions, page and bundle budgets) run on it at every gate. This skill's second job is to make sure such a check exists.

---

## DESIGN — Performance Architecture Review

**Goal:** Identify structural performance risks before implementation begins.

### Steps

1. **Map data flows** — What data is read, written, and how often? What are the expected volumes?
2. **Identify hot paths** — Which operations will be called most frequently? Which are on the critical path for user-facing response time?
3. **Apply the design checklist below.**
4. **Produce performance requirements** — Concrete constraints the implementation must satisfy.
5. **Name the deterministic check to add.** Read the repo's `AGENTS.md` `## Verification` table. When the Performance row is missing, or has no command, propose the tool for the repo's stack from `new-project`'s `references/verification-contract.md` catalogue (*A stack not in the catalogue* when it has none): the tool, its current stable version, the command, and the requirement from step 4 it would hold. It is a new dependency: the plan adds it as a task only after the human approves it. A row with a command, `n/a` or `declined` → `none needed`, quoting the row: a declined tool is never proposed again.

### Design Checklist

**Query & Data Access Patterns**
- [ ] Are collection relationships traversed in a way that will generate N+1 queries?
- [ ] Is pagination defined for every endpoint or query that returns a list? (No unbounded result sets)
- [ ] Are filter and sort fields covered by indexes, or will queries do full table scans?
- [ ] Are aggregate queries (COUNT, SUM, GROUP BY) on large tables feasible without materialized views or counters?
- [ ] Are there joins across tables that will be large? Is the join order and index coverage considered?

**Caching Strategy**
- [ ] Are expensive or frequently-read computations identified as cache candidates?
- [ ] Is the cache invalidation strategy defined? (What triggers invalidation? TTL vs event-based?)
- [ ] Are there cache stampede risks on high-traffic keys?

**Background Jobs & Async Processing**
- [ ] Are heavy operations (email, file processing, external API calls, large data mutations) moved to background jobs?
- [ ] Are job queues sized and prioritized appropriately? (Latency-sensitive vs bulk jobs separated)
- [ ] Are there fan-out risks? (One event triggering thousands of jobs)

**External Dependencies**
- [ ] Are external API calls on the critical path? Should they be async or cached?
- [ ] Is there a timeout and circuit breaker strategy for external dependencies?
- [ ] Are bulk operations used where available instead of per-item API calls?

**Concurrency**
- [ ] Are there race conditions on shared resources (counters, limited inventory, account balances)?
- [ ] Is the locking strategy defined (optimistic vs pessimistic) and appropriate for the expected contention?

**Output budget** (CLAUDE.md): no findings → `Performance review — DESIGN: 🟢 <verdict>` plus the *Deterministic check to add* line; otherwise failures only, ≤40 words each.

### Output

```
## Performance Design Review: [Feature / Component]

### Hot Paths Identified
- [Path]: [expected call frequency and data volume]

### Risks Found

| # | Area | Risk | Severity | Recommendation |
|---|------|------|----------|----------------|
| 1 | Queries | N+1 on user → posts relationship | 🟠 High | Eager load or use a join |
| 2 | Caching | No invalidation strategy for dashboard counters | 🟡 Medium | Define TTL or event hook |

### Performance Requirements (must satisfy in implementation)
- [ ] [Requirement]

### Deterministic check to add
[tool vX.Y — command — holds requirement N; new dependency, needs approval] / none needed: Verification row `<command>`

### Verdict
🟢 Clear to implement / 🟠 Implement with constraints noted / 🔴 Redesign needed
```
