---
name: data-integrity
description: Database integrity review for schema design and the constraints migrations introduce. Trigger automatically when designing a data model or database schema, writing or reviewing migrations, adding or modifying relationships between models, handling deletions or state transitions, or working with financial data, counters, or any field where correctness is critical. Also invoke explicitly with "design this schema", "review this data model", or "will this cause data loss?". Do not skip this for small schema changes — constraint gaps are among the most expensive bugs to fix in production. Design time only (feature-workflow gate 2d): finished code is covered by the repo's Verification checks, and this skill names the one to add when it is missing.
---

# Data integrity

Data integrity problems are silent: no exception is raised when a foreign key is missing and an orphaned record silently breaks a query three months later. This skill enforces integrity at the database level — not only in application code.

## Phase Selection

| You have | Phase to run |
|---|---|
| A data model description, ER diagram, or schema design | **DESIGN** |
| A migration file, schema change, or existing schema to review | **DESIGN** on the schema it produces; the migration's own safety (locking, backfill, reversibility) belongs to `migration-safety` |

Design time only. Built schema is not re-reviewed at feature-workflow phase 5 (42 measured
phase-5 runs found no major gap): the repo's `## Verification` checks for Data and queries (a
model-vs-schema constraint check, statement and lock timeouts) run on it instead. This skill's
second job is to make sure such a check exists.

---

## PHASE 1: DESIGN — Schema Integrity Review

**Goal:** Ensure the data model is correct by construction — constraints enforced at the DB level, not trusted to application logic alone.

### Checklist

**Referential Integrity**
- [ ] Every foreign key column has a `FOREIGN KEY` constraint defined in the database — not just at the ORM/model level
- [ ] Cascading behavior is explicitly defined: `ON DELETE CASCADE`, `ON DELETE RESTRICT`, or `ON DELETE SET NULL` — never left to default or handled only in application code
- [ ] Orphan prevention: are there paths where a referenced record can be deleted while children exist?

**Column Constraints**
- [ ] Required fields have `NOT NULL` at the database level — not just `validates :presence` in the model
- [ ] Fields with a fixed set of valid values use a `CHECK` constraint or a DB enum — not just application-level validation
- [ ] Numeric fields that cannot be negative (prices, quantities, counts) have `CHECK (column >= 0)`
- [ ] String fields with known max length have appropriate type sizing

**Uniqueness**
- [ ] Unique fields have a `UNIQUE` index at the database level — not just `validates :uniqueness` (which has race conditions)
- [ ] Composite uniqueness constraints (e.g., one entry per user per day) use a composite unique index

**Defaults**
- [ ] Columns with sensible defaults have `DEFAULT` defined at the DB level for consistency across all write paths
- [ ] Timestamps (`created_at`, `updated_at`) have DB-level defaults

**Counters and Balances**
- [ ] Fields that represent totals, balances, or counts are protected against concurrent writes (optimistic locking, advisory locks, or DB-level transactions)
- [ ] Financial amounts stored as integers (cents) — never floats

**Soft Deletes (if used)**
- [ ] Soft delete column (`deleted_at`, `discarded_at`) has a partial index on the non-deleted rows for query performance
- [ ] Unique constraints account for soft deletes (a "deleted" email should not block re-registration)
- [ ] Foreign key semantics are defined for soft-deleted records: are children still accessible?

**State Machines**
- [ ] Valid state transitions are enumerated and enforced — not an open string field
- [ ] Invalid states cannot be written directly to the DB (CHECK constraint on state column, or DB enum)

**Deterministic check to add.** Read the repo's `AGENTS.md` `## Verification` table. When the Data and queries row is missing, or has no command, propose the tool for the repo's stack from `new-project`'s `references/verification-contract.md` catalogue (*A stack not in the catalogue* when it has none): the tool, its current stable version and the command. It is a new dependency: the plan adds it as a task only after the human approves it. A row with a command, `n/a` or `declined` → `none needed`, quoting the row: a declined tool is never proposed again.

**Output budget** (CLAUDE.md): no findings → `Data integrity — DESIGN: 🟢 <verdict>` plus the *Deterministic check to add* line; otherwise failures only, ≤40 words each.

### Output — DESIGN phase

```
## Data Integrity Review: [Model / Schema]

### Constraint Gaps

| # | Table | Column / Relationship | Gap | Fix |
|---|-------|-----------------------|-----|-----|
| 1 | orders | user_id FK | No DB-level foreign key | Add FK constraint with ON DELETE RESTRICT |
| 2 | products | price_cents | Can be negative | Add CHECK (price_cents >= 0) |
| 3 | memberships | (user_id, plan_id) | Uniqueness only in model | Add composite UNIQUE index |

### Recommendations
- [Non-blocking suggestions]

### Deterministic check to add
[tool vX.Y — command — catches gaps like rows 1–3; new dependency, needs approval] / none needed: Verification row `<command>`

### Verdict
🟢 Schema is sound / 🟠 Add constraints before implementing / 🔴 Redesign needed for [area]
```

