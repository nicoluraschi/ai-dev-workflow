# Verification contract

What every project must check before a change ships, independent of stack, and which tool checks
it in the stacks we use. Read by `new-project` (scaffolding a repo), `adopt-project-layer`
(reconciling one) and the workflow gates.

**Why:** an AI review of the code is an opinion. A check that runs gives the same answer every
time, in CI and on every change. Measured on real gate logs, AI performance and data reviews of
finished code almost never found anything, while the bugs code review did find were mostly in
classes a tool catches (production config that fails to boot, keyboard and accessibility
regressions, migrations that break the running app, regex anchors, races). Areas a tool can check get a tool.
AI review keeps what tools cannot see: logic, spec drift, authorization, design.

## The rule

Each repo declares, in the `## Verification` section of its `AGENTS.md`, one row per area:

```
## Verification
| Area | Check (one command, runnable locally) | Runs in |
|---|---|---|
| Performance | <command> | pre-push · CI |
| Migrations | n/a — no database | — |
```

- **Every core area has a row**: a command, `n/a — <reason>`, `declined — <date>, <why>`, or
  `gap — <tool>`. An `n/a` reason names what the repo lacks (`no database`, `no UI`, `no public
  API`), never effort or time. `declined` records that the human turned the area's tool down, so a
  gap that was decided is never confused with one that was forgotten. `gap` names the tool that
  would fill an area nothing checks yet.
- **A conditional area gets a row only when its trigger holds**, and then follows the same rule.
- **The command is the same locally and in CI.** A check that runs only in CI is the one nobody
  reproduces.
- **Every new tool is a new dependency**: propose it with its current stable version, and add it
  only after the human approves that dependency.
- A check that exists but does not block (an audit piped to `|| true`, a warning-only linter)
  is written as such in the row (`advisory`), so nobody counts it as a gate.

## Proposing a missing check in a plan

When writing a light or Tier A/B plan, compare the areas it will touch (the map in *Running the
checks at a gate*) with the repo's `## Verification` table.

- **Propose** for each touched area with no row, a `gap` row not yet approved, or a `TODO`, and for
  an `n/a` row whose reason this plan makes untrue (the first page in a repo with `no UI`). A row
  with a command is covered, whatever it says it leaves out.
- **One line per area**, in the brief's item 6: tool and version (from the *Catalogue*), what it
  would catch in this change, its run time, and any licence fee. The answer is `adopt` or
  `decline`; `go` alone does neither, and the area is asked again next time.
- **Record the answer** in the area's row, in the same PR: `declined — <date>, <why>`, or
  `gap — <tool>, approved <date>` until the tool is in. Either one is never proposed again.
- **Adopting it**: from a light plan, its own PR, since a dependency would make the feature
  Tier B. From a Tier A/B plan, a task in the plan, added only on `adopt`. Where gate 2d runs, its
  *Deterministic check to add* is the proposal for Performance or Data and queries, asked the same
  way: don't write a second one, unless it answers `none needed` on an `n/a` row this plan makes
  untrue.
- **Approved but not in yet**, when the plan touches the area: a light plan names the pending PR in
  one line; a Tier A/B plan adds the task and lists it in item 4 with its version.
- **No table** in the repo: one line naming `adopt-project-layer`, and no tool list.

## Running the checks at a gate

`trivial-lane-check` and `feature-workflow` phase 5 run this after the suite is green, in place of
an AI review of the finished code.

1. Read the `## Verification` table of the repo's `AGENTS.md`.
2. Work out which areas the diff touches, from the changed files and lines:

   | Area | Touched by a change to |
   |---|---|
   | Performance | a query, a loop over records, a job, a cache, a page or bundle entry |
   | Data and queries | a model, a schema file, a query |
   | Migrations | a migration |
   | Security | any application code |
   | Robustness | a parser, money or date logic, an external call |
   | UI, Accessibility | a view, component, page or stylesheet |
   | Supply chain | a dependency manifest or lockfile |
   | API compatibility | an API route, serializer, or OpenAPI or schema file |
   | Maintainability | any application code |
   | Operability | config, boot, deploy, health check, environment |
   | LLM evals, Privacy, SEO and i18n | a prompt or model call; logging or storing personal fields; a public page or translation file |

3. For each touched area: a command runs once, even when its row says it also runs at pre-push,
   unless the suite already covered it. A row is **covered by the suite** when the full suite
   passed on this content and the row's command only runs tests that suite ran: the same runner,
   a path or filter inside the suite's scope, and no extra env var, flag or config (a Playwright
   row is not covered by a suite that runs only Vitest; `PROSOPITE=1 rspec spec/perf` is not
   covered by `rspec`). Such a row is named, not run. Rows outside the suite always run: SAST,
   dependency audits, lint, typecheck, static checks. With no full run, or when in doubt, run the
   row. The command stays in the table: it is the one to run when no full run happened. A
   failure is fixed like a red suite; an `advisory` row's failure is reported, not fixed. `n/a`
   and `declined` rows are named, not run. An `on demand` row is named, not run. When the diff itself changes the `## Verification` table, list the changed rows and run them
   only after the human's OK: a row is a command the agent will execute.
4. **Gaps never block.** No table, a touched area with no row, or a `gap` row (or a `TODO`) is
   reported as a gap in the gate's output and the PR's **Review** line.

```
Verification  ✅ Security (bundle exec brakeman -q), Migrations n/a — no database
              covered by suite: Performance (bundle exec rspec spec/perf)
              gap: no Accessibility row
```

## Areas

Core: every project.

| Area | What it protects against | Kind of check |
|---|---|---|
| Performance | N+1 queries, unbounded work, slow pages, heavy bundles | query-count assertions or an N+1 detector that fails tests; page and bundle budgets |
| Data and queries | rows the models accept but the database should refuse, runaway queries | model-vs-schema constraint check; statement and lock timeouts set |
| Migrations | a migration that locks a table or breaks the code still running | migration linter that fails on unsafe operations |
| Security | known vulnerabilities, injection, broken authorization | SAST; request tests per role for every protected route |
| Robustness | input edge cases, failures of external calls | property-based tests on parsers and money/date logic; tests for timeout, retry and error responses of every external call |
| UI | broken interaction flows | component tests with user events; end-to-end tests of key flows |
| Accessibility | screens keyboard and screen-reader users cannot use | automated axe scan in tests; a11y lint rules |
| Supply chain | vulnerable or abandoned dependencies | dependency audit that fails on high severity; lockfile committed; Renovate or Dependabot |
| API compatibility | a change that breaks a client already deployed | OpenAPI (or schema) diff that fails on a breaking change; contract tests between client and API |
| Maintainability | dead code, duplication, tangled modules | dead-code and duplication checks; module-boundary rules; strict types |
| Operability | a deploy that cannot be observed, checked or undone | health endpoint tested; boot check with production config; error tracking wired; rollback and backup-restore steps written and drilled |

Conditional:

| Area | When | Kind of check |
|---|---|---|
| LLM evals | the product calls a language model | a golden-set eval of each prompt, run before a prompt or model change ships |
| Privacy | the product stores personal data | tests that logs and error events carry no personal fields; tests of retention and deletion |
| SEO and i18n | public web pages, or more than one language | SEO audit budget; translation-key parity test |

## Complexity limits

They apply to new code only: a limit on how many paths one function may have fails the lint run,
and the functions already over it are exempted one by one when the limit is adopted. Never raise
the limit to fit old code, and never exempt a whole file: both let new code through. Where the repo
already runs the linter this is configuration, not a new dependency. Start from the tool's default.

## Mutation testing

It changes the code in small ways and reports each change no test noticed, so it finds tests that
run code without checking it. It is slow: about mutants × the time of the tests covering each ÷
workers, so minutes for a diff and hours for a repo. Measure it when adopting.

- **Where**: changed files with money, date, permission or parser logic.
- **When**: on demand, after the last review fix and before the PR; never at a gate or on push.
- **Row**: its own, `Robustness · mutation`, `advisory`, with `on demand` under *Runs in*. A
  surviving mutant is a test to consider, not a failure.

## Catalogue

Proven tools per stack. They are starting points, not truth: confirm each still fits and pin its
current stable version when adopting it. "None standard" means no common tool exists, so the row
names the test to write in the repo's own suite.

### Ruby on Rails

| Area | Tools |
|---|---|
| Performance | `prosopite` (raises on N+1 in tests); `config.active_record.strict_loading_by_default`; `assert_queries_count` (Rails 7.2+) or `db-query-matchers` |
| Data and queries | `database_consistency`; `statement_timeout` and `lock_timeout` under `variables:` in `database.yml` |
| Migrations | `strong_migrations` |
| Security | `brakeman`; request specs per role |
| Robustness | `prop_check` or `rantly`; WebMock to stub timeouts and errors; mutation: `mutant` with `--since <base>`, in an open-source repo only (closed source pays per developer), otherwise none standard |
| UI | system tests (Capybara) on server-rendered views |
| Accessibility | `axe-core-rspec` / `axe-core-capybara` |
| Supply chain | `bundler-audit` (blocking); Dependabot or Renovate; `license_finder` |
| API compatibility | `rswag` or `committee` against the OpenAPI file; `oasdiff breaking` in CI |
| Maintainability | `rubocop` with `rubocop-rails`; complexity: `Metrics/CyclomaticComplexity` and `Metrics/PerceivedComplexity`, old offenders exempted by a `rubocop:disable` directive around each method (not `.rubocop_todo.yml`, which raises the limit or exempts files); `flay` (duplication); `debride` (dead code); `packwerk` (boundaries) |
| Operability | `/up` health check (Rails 7.1+) tested; a boot check with `RAILS_ENV=production`; Sentry |

### Node and TypeScript (Next.js/React web, Node API)

| Area | Tools |
|---|---|
| Performance | `@lhci/cli` budgets (web); `size-limit` (bundle); none standard for query counts: assert them through the ORM's query event or logger |
| Data and queries | `prisma migrate diff` or `drizzle-kit check` (schema drift); `statement_timeout` in the connection config |
| Migrations | `squawk` (Postgres SQL migrations) |
| Security | `eslint-plugin-security` or `semgrep`; request tests per role |
| Robustness | `fast-check`; `zod` at every boundary; MSW for network failures; mutation: `@stryker-mutator/core` with `--mutate <changed files>` |
| UI | Testing Library with `user-event`; Playwright for key flows |
| Accessibility | `@axe-core/playwright`; `eslint-plugin-jsx-a11y` |
| Supply chain | `npm audit` / `pnpm audit --audit-level=high` (blocking); Renovate or Dependabot; lockfile |
| API compatibility | `oasdiff breaking`; a typed client generated from the OpenAPI file |
| Maintainability | `tsc` with `strict`; complexity: ESLint `complexity`, old offenders recorded by `--suppress-rule complexity`, or Biome `noExcessiveCognitiveComplexity` set to `error`, exempted by `biome lint --suppress` with `--only` that rule; `knip` (dead code and unused dependencies); `jscpd` (duplication); `dependency-cruiser` (boundaries) |
| Operability | health route tested; boot with production env validated (`zod` env schema); Sentry |

### Python

| Area | Tools |
|---|---|
| Performance | `pytest-benchmark`; `assertNumQueries` (Django) or `nplusone` |
| Data and queries | `makemigrations --check` (Django) or `alembic check`; `statement_timeout` in the connection |
| Migrations | `django-migration-linter` or `squawk` |
| Security | `bandit` or `semgrep`; request tests per role |
| Robustness | `hypothesis`; `respx` or `responses` for network failures; mutation: `mutmut run "<changed module>*"` |
| UI | Playwright for Python |
| Accessibility | axe through Playwright |
| Supply chain | `pip-audit` (blocking); lockfile (`uv.lock`); Renovate or Dependabot |
| API compatibility | `schemathesis` against the OpenAPI file; `oasdiff breaking` |
| Maintainability | `ruff`; complexity: its `C901` rule, old offenders exempted by a `noqa` comment (`ruff check --select C901 --add-noqa`); `mypy` or `pyright` strict; `vulture` (dead code); `import-linter` (boundaries) |
| Operability | health endpoint tested; Sentry |

### Go

| Area | Tools |
|---|---|
| Performance | `go test -bench` with `benchstat`; `pprof` for investigation |
| Data and queries | none standard: constraints live in migrations, with tests that the database refuses bad rows |
| Migrations | `atlas migrate lint` or `squawk` |
| Security | `gosec`; request tests per role |
| Robustness | native fuzzing (`go test -fuzz`); `go test -race`; mutation: `gremlins unleash --diff <base>` |
| UI | usually n/a |
| Accessibility | usually n/a |
| Supply chain | `govulncheck` (blocking); `go mod verify`; Renovate or Dependabot |
| API compatibility | `oasdiff breaking`, or `buf breaking` for protobuf |
| Maintainability | `golangci-lint` (with `unused`, `dupl`); complexity: its `gocognit`, old offenders exempted by `//nolint:gocognit` (`new-from-merge-base` would mute every linter's old findings); `go vet` |
| Operability | health endpoint tested; Sentry or OpenTelemetry |

### Any stack: conditional areas

- **LLM evals**: `promptfoo`, or a golden-set test in the repo's own runner.
- **Privacy**: none standard: a test that a request carrying personal fields leaves none in logs
  or in a captured error event; a test of the deletion and retention paths.
- **SEO and i18n**: the SEO category of `@lhci/cli`; `i18n-tasks` (Rails) or a key-parity test
  across message catalogues.

## A stack not in the catalogue

1. Research the current tools for each core area: the ecosystem's official docs and its most
   used maintained packages (Context7 or the web), favouring tools with a recent release.
2. Propose one tool per area, with its current stable version and the command, or `n/a — <reason>`.
3. The human approves each dependency.
4. Add the stack's table here in a PR to this repo, so the next project starts from it.
