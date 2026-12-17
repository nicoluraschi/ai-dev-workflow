# PR descriptions

Conventional Commits title. Body in this order, omitting (not "N/A") what doesn't apply:
**Why** (goal; `Closes #n`, spec path) · **What** (a few lines, no file tour) · **How to verify**
(URL + click path, or the command) · **Review order** (≥5 files: read first, why) · **What to
check** (≤5 real `path:line — what to look at — how it breaks` bullets, explained against stacks I
use daily).
Omitted unless the diff touches frontend code.
Frontend code: a frontend app dir, else `.tsx .jsx .vue .svelte .css .scss`, view templates,
Tailwind config; never lockfiles or generated files. · **Risks & rollback** (a migration always
says) · **Review** (one line: lane, tier, gates run, suite count + coverage, Verification gaps
when any) · **Deferred** (and
where tracked). Scope changed after a push → `gh pr edit --body`.

A fix traced to a PR already merged here ends the body with one line per escaped PR, exactly
`Escapes: #<n>[ gate=<id>|none-could][ prod=yes|no][ jira=<KEY>]` as plain text starting the line
(no backticks, list marker or indent, or the scan never sees it): `<n>` the escaped PR, `gate=`
the gate-log gate id that should have caught it (`none-could` if no gate could), `prod=yes` when
it reached production, and `jira=` with the Bug's key whenever a Jira Bug exists for it, so the
two records count as one escape. Omit an option you can't say. No line when the defect never
merged.
