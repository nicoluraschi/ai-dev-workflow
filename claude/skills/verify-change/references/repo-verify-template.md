# Template — a repo's `verify` skill

Copy to `<repo>/.claude/skills/verify/SKILL.md` and replace every `<…>` with what this repo really
does. Delete the surfaces the repo does not have. Every command must be one the developer has run
here; a pre-filled stack default is flagged as such until confirmed. A recipe that still reads like
this template is one nobody wrote.

Keep it fast and reliable: it is the repo's smoke-test harness. When a step is flaky, fix the step
here, never retry around it.

```markdown
---
name: verify
description: Recipe data for `verify-change`: how to boot, drive and inspect <repo>. Not invoked on its own; to check a change in the running app, use `verify-change`, which reads this file as data.
---

# Verify <repo>

## Boot
- Command: `<e.g. bin/dev | pnpm dev | docker compose up -d web>`
- Port: `<3000>` — if it is taken, reuse the running instance when it is this repo's; never kill
  another process.
- Health check: `<curl -fsS http://localhost:3000/up>` → `<200>` within `<30>` s.
- Seed / fixtures: `<bin/rails db:seed | none>`; a local test user: `<how to get one, never a real
  account>`.

## Drive, per surface
- **Web UI** — done inside the `ui-reviewer` launch: base URL `<http://localhost:3000>`, how to
  sign in locally `<…>`, the routes worth knowing `<…>`.
- **API** — `<curl -sS -X POST http://localhost:3000/api/… -H 'Content-Type: application/json' -d '{…}'>`;
  auth header for the local user `<…>`.
- **Jobs** — how to run one now: `<bin/rails runner 'FooJob.perform_now(…)' | pnpm job foo>`; where
  its effect shows `<table, log line, file>`. A job with an external side effect (email, payment,
  a third-party API) names the stub or sandbox it runs against here: `<letter_opener | Stripe test
  mode | none — not driven>`.
- **CLI** — `<bin/tool args>`; expected exit code and output shape.

## Inspect
- Logs: `<log/development.log | the dev server's stdout>`.
- Data: `<bin/rails runner 'p Foo.last' | psql … -c 'select …'>`, read-only queries only.

## Teardown
`<nothing — leave it up | docker compose stop>`. Leave the app up for the developer (CLAUDE.md),
unless this step started a container they would not expect.

## Never
- Drive a remote, staging or production URL, or use real credentials.
- Boot against a remote database or service (`DATABASE_URL`, `.env`, a tunnel or port-forward).
- Write anything outside the local development database and temp files.
```
