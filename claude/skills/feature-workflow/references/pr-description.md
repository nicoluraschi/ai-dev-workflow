# PR descriptions

Conventional Commits title. Body in this order, omitting (not "N/A") what doesn't apply:
**Why** (goal; `Closes #n`, spec path) · **What** (a few lines, no file tour) · **How to verify**
(URL + click path, or the command) · **Review order** (≥5 files: read first, why) · **What to
check** (≤5 real `path:line — what to look at — how it breaks` bullets, explained against stacks I
use daily).
Omitted unless the diff touches frontend code.
Frontend code: a frontend app dir, else `.tsx .jsx .vue .svelte .css .scss`, view templates,
Tailwind config; never lockfiles or generated files. · **Risks & rollback** (a migration always
says) · **Review** (one line: lane, tier, gates run, suite count + coverage) · **Deferred** (and
where tracked). Scope changed after a push → `gh pr edit --body`.
