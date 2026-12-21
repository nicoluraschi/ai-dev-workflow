# Design principles

Questions to ask of a design before code exists. Read when writing a light or Tier A/B plan, and
by Codex at gate 2b. The `simplicity-reviewer` agent asks *Simplicity* and *Structure* again of the
finished code (phase 6).

**How to use it.** Ask only the questions the change touches. An answer that exposes a real failure
changes the plan; the rest is not written down. Judge against this project's scale: a pattern that
only pays off at ten times the size is itself a Simplicity failure. The repo's own conventions win
over this page. Security has its own gate in every lane. The deeper schema and performance reviews
(2d) run for Tier A/B only, so a light plan answers *Query cost* here.

## Simplicity

- **Need.** Does every new class, option, layer and dependency serve an acceptance criterion of
  this change? *Otherwise:* we maintain and test code nobody asked for.
- **Simpler option.** Is there a version with fewer moving parts, or an existing function, framework
  feature or database feature that already does this? *Otherwise:* the repo gains a second way to do
  the same thing.
- **Abstraction.** Does each new abstraction have two real uses today that change for the same
  reason? *Otherwise:* code that is alike by coincidence gets joined, and the shared part fills with
  conditionals.
- **Readable flow.** Can someone new follow the main path without jumping through several files?
  *Otherwise:* every later change starts by rediscovering how it works.

## Structure

- **Placement.** Does the logic go where this repo already keeps that kind of logic? *Otherwise:*
  the next change finds one copy of a rule and misses the other.
- **Cohesion.** Can you say what each touched file is for in one sentence, still true after this
  change? *Otherwise:* a large model, component or client keeps absorbing unrelated work.
- **Coupling.** Can each side change its internals without the other changing? *Otherwise:* a small
  edit breaks callers that should not know about it.
- **Duplicated knowledge.** Does each business rule live in exactly one place? *Otherwise:* two
  copies drift and the product contradicts itself.
- **External services.** Is a third-party API reached through one module of ours, so its types and
  errors stay there? *Otherwise:* a provider change touches the whole codebase.

## Data and concurrency

- **Idempotency.** Can every job, webhook, retry and double click run twice with the effect
  happening once, backed by a unique key? *Otherwise:* a retry charges, emails or creates twice.
- **Races.** If two requests do this at the same moment, does one atomic statement, lock or
  constraint decide the result? *Otherwise:* a read-then-write silently loses an update.
- **Two systems.** When a change writes to the database and also calls a queue or API, is it decided
  what happens if the second step never runs? *Otherwise:* the two disagree and nothing reports it.
- **Query cost.** Does the number of queries stay the same as the list grows, with each filter and
  sort on a large table backed by an index? *Otherwise:* the screen is fast in development and slow
  with real data.
- **Source of truth.** Does every cached, copied or derived value have one owner and a defined
  moment when it refreshes? *Otherwise:* users see stale data with no way to correct it.

## Failure

- **External calls.** Does each one have a timeout, and a decided result for the user when it is
  slow or down? *Otherwise:* someone else's outage becomes ours.
- **Retries.** Are only temporary errors retried, with a limit and growing waits? *Otherwise:* a
  permanent error loops forever, or retries flood a service that is recovering.
- **Visible errors.** Does every caught error reach the user, the caller or the error tracker?
  *Otherwise:* the feature is broken and nobody knows.
- **Partial work.** If this stops halfway, is what remains valid or safe to run again? *Otherwise:*
  someone repairs data by hand.

## Interfaces

- **Additive change.** Do clients already deployed keep working, with no field removed, renamed,
  retyped or given a new meaning? *Otherwise:* an old client breaks, or computes wrong values
  without an error.
- **Bounded lists.** Does every list endpoint have a limit and a stable order with a unique
  tiebreaker? *Otherwise:* it slows as data grows, and pages skip or repeat rows.
- **Honest errors.** Does a failure return a failing status and a stable code? *Otherwise:* clients
  and monitoring count failures as successes.
- **Hard to misuse.** Is the wrong call impossible or loud, through types, required arguments or
  names? *Otherwise:* the next caller gets it wrong and nothing complains.
