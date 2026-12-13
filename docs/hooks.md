# Hooks — design rationale

The [README](../README.md#️-hooks--the-guarantees) lists what each hook does. This page explains
why they are built the way they are.

## The edit guard

The protected roots are a tuple, so a new root is data, not code, and they are deliberately not
env-overridable: this is the guard that must not be self-bypassable.

**It's wider than it first looks.** The guard resolves symlinks, and most of the live config
(`~/.claude`, `~/.codex`, `~/.config/zed`, `~/.config/git/ignore`, `~/.config/zsh`, the CLIs in
`~/.local/bin`) symlinks into this repo. All of it is blocked on `main`. That's the point: config
changes get a branch like any other change. `~/.claude/projects/` (memory, transcripts) is real,
not symlinked, and stays writable.

Any `ai-profile.md` under `docs/` stays blocked whatever its casing or nesting: it authorizes
sending a repo's artifacts to a second AI provider — an authorization record, not a spec.

Bash writes are detected, not blocked, by `uncommitted-on-main.py` (Stop hook).

## Per-hook design

- **`no-commit-on-red.py`** reads the *summary line* of the most recent test run, not the exit
  code, because a pipe (`rspec 2>&1 | tail -12`) makes the exit status `tail`'s. Silence isn't
  red: if no suite ran, the commit goes through. A red *full* run holds until a green full run of
  the same suite (rspec, jest, pytest); a green related-tests run doesn't clear it.
- **`suite-form-guard.py`** acts only where the repo's lefthook pre-push runs that runner (RSpec,
  or Jest/Vitest via `npm test`/`pnpm test`) through `suite-queue`. A full run in another form
  never matches the push's argv, so the push would rerun it; the deny names the form that does
  match. Related-test forms (files, patterns, `--findRelatedTests`, `vitest related`) stay
  allowed. It also denies a push that disables the pre-push hook, in such a repo and in any
  checkout of the public repo, where that hook is the privacy guard. There it is deny by default:
  only a plain `git push` with standard options passes.
- **`public-text-guard.py`** keeps private text out of the public repo's GitHub text. A checkout
  is *public* when it, or a worktree of it, is the clone named in
  `~/.config/ai-workflow/public-repo`, or its `origin` is the public repo; a `gh` call also counts
  when its flags, a URL, an API path or `GH_REPO` name the public repo. There, every `gh` call
  that is not read-only has its arguments and the files it uploads piped through
  `scripts/privacy-check --private --stdin`, taken from the configured clone rather than from a
  worktree that may hold an outsider's branch. It denies on a hit, on a non-zero exit, on a write
  it cannot extract text from, and on any shell form it cannot resolve statically. Everywhere,
  public or not, it denies edit-tool writes and common shell writes to `~/.config/ai-workflow/`
  (the trusted paths and lists there are edited by hand), and in a public checkout the same writes
  to `lefthook-local.yml`. A Bash command whose text names that dir anywhere (quotes, `$(...)`,
  backticks, `bash -c`) is denied unless every part naming it is a plain read such as `cat`, `grep`
  or `ls`. It also reads MCP calls (`mcp__.*`): a path in the tool input (see
  `gate-state-guard.py`) under that dir is denied. From any cwd it also guards a **public
  checkout's git plumbing** (the configured clone, its worktrees, and any checkout a path in the
  call sits in that counts as public): `config*`, `hooks/`, `info/` and `worktrees/` of its git
  dir and common dir (and its `commondir`/`gitdir` files), the gitfile, `scripts/pre-push`,
  `scripts/privacy-check`, `scripts/check-links`, `.privacy-allow`, any `lefthook*` file and
  `.github/workflows/`, any case. Edit-family and MCP paths there are denied, Bash follows the same
  plain-read rule as `gate-state-guard.py`'s classes (below), and a `git config` write (anything
  but a read flag with only passive ones, or `get`/`list`) is denied when its repo (`-C`,
  `--git-dir`, `GIT_DIR`, `GIT_COMMON_DIR`, the cwd) is public or its `--file` is in the set, and,
  while a public checkout is in reach, when a variable hides the repo or git runs behind
  `timeout`, `xargs`, `find -exec`, `sudo` or a config alias. Its git calls share one 5 s deadline
  (at most 32 checkouts); past it the call is denied. The same paths in a private repo stay
  writable. A backstop, not a sandbox. Inside a guarded case
  any internal error denies. Its tokenizer and the MCP path walk live in `shell_writes.py`, shared
  with `gate-state-guard.py`; a helper that cannot load makes the hook deny every call.
- **`gate-state-guard.py`** stops the agent from switching its own gates off. It denies Edit,
  Write and NotebookEdit on the resolved path of the audit state dir (`CLAUDE_AUDIT_STATE_DIR`,
  and always `~/.claude/.audit-state`), the scanner pointer and the extra scanner it names (plus
  that scanner's directory, since it reads files beside itself), and any Bash command whose text
  names one of them or `.audit-state`, reads included (the Read and Grep tools stay open). It also
  judges MCP calls (`mcp__.*`, e.g. chrome-devtools `take_screenshot` with a `filePath`): every
  string under a key whose name contains `path` or `file` (any case), every other string with a `/`
  and no `://`, and every `file://` URL (decoded) is a path, resolved against the call's cwd and the
  project dir, and denied when the requested or the resolved form lies in one of those targets (an
  `a://x` string counts as a path when an entry named `a:` exists there, since Bash can plant one).
  It also denies **settings files**: Edit, Write and NotebookEdit to any `.claude/settings.local.json`
  (requested and resolved path, any case, a leaf symlink included); Edit and Write to any project
  `.claude/settings.json`, judged on the file the edit would leave (denied when it holds
  `disableAllHooks`, `hooks`, any `env` key or any `enabledPlugins` entry, when an Edit's
  `old_string` is absent, or when the text does not parse but names one); Bash and MCP paths to
  either. The config repo's own
  `claude/settings.json` is unaffected. And the **files behind the `~/.claude` links** (the hooks and
  their helpers in the main checkout, settings.json, CLAUDE.md, agents, commands, each skill link):
  Bash and MCP paths into them are denied; Edit-family there is `block-edits-on-main.py`'s. The
  same goes for **`~/.claude/plugins/`** (a plugin's hooks run in every session), except that
  Edit, Write and NotebookEdit there are denied here too; Claude Code's own writes are not agent
  tool calls and are unaffected. Two more classes: **`~/.claude` links** (`~/.claude` and
  `~/.claude/skills` themselves, as the path or a parent of it: `rm -rf ~`, `mv ~/.claude x`,
  `cd ~ && rm -rf .claude`, `cp -R x ~/.claude`; `~/.claude/foo` and `plans/` are not hit by this
  class; everything under `~/.claude/skills/`, a new entry included, is, and so is an Edit, Write,
  NotebookEdit or MCP path whose first component under `skills/` is not an existing symlink; a path
  through an existing skill link stays `block-edits-on-main.py`'s) and **transcripts**
  (`~/.claude/projects/`, both homes, requested and resolved: Edit, Write, NotebookEdit and MCP paths
  there are denied unless both forms lie under `<project>/memory/`, so a `memory` link that resolves
  elsewhere in `projects/` is denied; Bash gets no memory exemption), and **the global git config**
  (`~/.gitconfig`, `~/.config/git/config`, `$XDG_CONFIG_HOME/git/config`: a global
  `core.hooksPath` would run every push unguarded; `git config --global|--system` writes, option
  prefixes such as `--gl` included, are denied as well, and so is any `git config` behind
  `timeout`, `xargs`, `find -exec`, `sudo` or a config alias, in any repo, and any `git`
  command carrying a `--global`/`--system` word that is not a literal `git config` read (an alias
  can stand for `config`), and any `git <subcommand>` that is not a git builtin (aliases, and
  `submodule`, `bisect`, `mergetool`, `lfs`: run those with `!`); reads pass). The transcripts class closes the
  forged-audit rows and the edited first `cwd` that feeds the settings-source scan. For these classes
  Bash follows one rule: a command naming one (by a path it works out to, a glob, a `cd`,
  a symlink, any case, or by text inside quotes, `bash -c` or an operand with a variable) is denied
  unless every segment is a plain read (`cat`, `grep`, `ls`, `find` without `-exec`/`-delete`,
  `sort` without `-o`/`-T`/`--compress-program` or their abbreviations, `uniq` with nothing after its
  input file, ...) with no output redirect to a file (`2>&1` and `/dev/null` pass), `$(`, backtick,
  `<(`, `>(`, `$'`, escaped whitespace, quoted or escaped operator (`";"`, `"<"`, `\|`) or exec
  option such as `rg --pre`. For the links, hook-file and transcript classes (not settings, plugins
  or the state dir) a segment `python3 <script>` is a plain read too when `python3` is the exact head
  word (no env prefix or wrapper, no `-c`/`-m` before the script, no output redirect) and the script,
  expanded and normalized, lies under `~/.claude/skills/` or the real directory a skill link there
  resolves to, with no `..` component, and nothing it is given
  names another protected path (a transcript may be: `python3 ~/.claude/skills/usage-audit/scripts/analyze.py`).
  A parent of `~/.claude` (`~`, `/`) is named only by a segment that acts on it (`rm`, `rmdir`,
  `unlink`, `chmod`, `chflags`, an `mv` source), never as a `cp`/`ln`/`mv` destination or by text.
  It also denies **a nested session without hooks**: a command segment naming `claude`
  (a path to it, `npx @anthropic-ai/claude-code`, a `cli.js`, inside `bash -c` too) with
  `--settings`, `--setting-sources`, `--dangerously-skip-permissions`,
  `--allow-dangerously-skip-permissions`, `--permission-mode bypassPermissions`, `--bare`,
  `--safe-mode`, `--restricted`, `--plugin-dir`, `--plugin-url` or `--agents` (`--flag value` or
  `--flag=value`), or with a `CLAUDE_CONFIG_DIR=`, `HOME=` or `CLAUDE_*=` prefix, or run
  as `claude plugin`/`plugins` with `install`, `enable`, `i` or `marketplace ... add` after it;
  `claude --version`, plain `claude -p` and `claude plugin list` pass. The tokenizer and that rule live in `shell_writes.py`, the settings
  readers in `settings_sources.py`; if either cannot load, every call is denied ("a guard helper
  could not load"). A speed bump against drift, not a boundary: a script that touches the state dir without
  naming it passes. Gate refusals name the gate and ask the agent to get the human to silence it; they print
  no path. **The human silences a gate** from the prompt with `!`, e.g.
  `! touch "$STATE/<session_id>.skip.<gate>"` (`audit-guard` also takes `<session_id>.skip` for
  all gates), where `$STATE` is the audit state dir; or `CLAUDE_*_SKIP=1` at launch. **Only the
  launch environment counts** for `CLAUDE_AUDIT_SKIP`, `CLAUDE_MAIN_DIRTY_SKIP`,
  `CLAUDE_RED_SUITE_SKIP`, `CLAUDE_SESSION_HYGIENE_SKIP`, `CLAUDE_AUDIT_STATE_DIR` and
  `CLAUDE_AUDIT_RETRY_SECONDS`: a settings file's `env` reaches the hooks as the same variables, so
  a gate ignores one that any settings file of the project dirs (the cwd and its ancestors, the
  transcript's first `cwd`, the launch `CLAUDE_PROJECT_DIR`, a launch `CLAUDE_CONFIG_DIR`'s `settings*.json`, their git top
  levels) or the user settings sets, or that it cannot judge (not a small regular file, unparseable),
  and its message says so. A symlink to a regular settings file is read at its target (the user's
  `~/.claude/settings.json` is one). A settings-sourced state dir falls back to the default; a
  gate that cannot load `settings_sources.py` ignores every one of these variables.
- **`settings-guard.py`** runs on `ConfigChange` and at Stop. A change to project or local settings
  that leaves a risky file (`disableAllHooks`, `hooks`, any `env` key, any `enabledPlugins` entry)
  or an unreadable one is blocked, and so is a user settings change where `hooks` (the whole hook
  objects: a changed `timeout` or `async` counts), `env` or `enabledPlugins` differs from the config
  repo's `claude/settings.json` at `HEAD`, or where `disableAllHooks` is anything but false
  (permissions, model and the other keys change freely); any error blocks. At Stop it names each risky or unreadable project or local settings file, never a value.
- **`uncommitted-on-main.py`** exists because, measured over 30 days, ~49% of file mutations go
  through Bash. It detects rather than prevents, and releases after two refusals so it can't trap
  a turn.
- **`session-hygiene.py`** never blocks — the right response is to finish the PR in flight
  *first*. It speaks once per trigger kind: session size (500 msgs or 8h), more than 4 sessions
  at once, and a PR opened from this session (so the next piece of work starts with a fresh
  context).
- **`audit-guard.py`** counts an audit only if the skill ran *after* the last triggering edit, so
  editing an audited file re-arms it. Only the skill named exactly `security-audit` counts, and a
  Stop whose transcript is missing, unreadable, empty or shorter than at the last check cannot show
  an audit ran, so it blocks; `CLAUDE_AUDIT_RETRY_SECONDS` must be a number above 0 and at most 5,
  else the 2s default. Residual: forged rows. An appended inline Skill row or `<task-notification>`
  row makes an audit count, and a notice has no provenance to check; `gate-state-guard.py` denies the
  agent's own transcript writes, but a row written by an opaque script, and a notice without
  provenance, still count. Inside a git checkout an owed `security-audit` refuses `git commit`,
  `git push` and `gh pr create` (also after `&&`, `;` or `|`) instead of the turn end, where it
  only reminds; an edit outside any checkout, `data-integrity` and `migration-safety` still block
  at Stop. That owed `security-audit` is also kept per checkout (`$STATE/checkouts/`, keyed by
  the checkout root), so a `/clear` does not drop it: the next session's commit from that checkout
  (the payload's `cwd`) is still refused, until an audit after the last edit shows in a transcript
  read at a commit or a Stop there, or in the session that made the edit. Residuals: a commit
  aimed at another checkout from a different `cwd` sees only its own session's debt; an audit is
  matched by time, not by file, so two sessions in one checkout (against the one-session-per-
  worktree rule) pay each other's debt. Stop and the commit gate each release after two refusals of their own, and each gate is silenced on
  its own, never all at once, with a silencer that expires after 4h. A repo whose domain collides
  with a keyword (a `ReadingSession` model vs `session`) lists per-skill terms to ignore in a
  tracked `.claude/audit-guard.json`: `{"ignore": {"security-audit": ["reading_session"]}}`.
  Editing that file owes a security audit itself.
- **`qa-agent-readonly.py`** is registered in `agents/qa.md`'s frontmatter `hooks:`, not in
  `settings.json`, so it runs only while the `qa` agent is active and costs no process on anyone
  else's Bash calls. A project agent named `qa` (by file name or frontmatter `name:`) would replace
  that agent and drop the hook, so `qa-agent-confirm.py` denies a `qa` launch where one exists (a
  directory added with `--add-dir`, and a session's `--agents`, are not checked). It still checks `agent_type == "qa"` as a second line; everywhere else it's
  invisible, which is the only way a guard like this survives. It blocks git writes, file
  mutations outside scratch paths, redirection into a real file in every form, in-place editors
  and interpreter one-liners that write. **Writes to the development database are allowed on
  purpose** — the rule is "QA doesn't change the thing it is judging", and edge-case data is part
  of the job. The threat model is a *helpful* agent "just fixing" the bug it found.

## The auto-mode classifier environment

`settings.json` carries an `autoMode` block: the environment description and extra `soft_deny`
rules the auto-mode classifier reads when deciding what may run without a prompt.
`claude auto-mode config` prints the effective result.

It follows the two-layer split. **The global block names no trusted repository** — only what's
true on any repo on this machine: the secret-file patterns (`.env*`,
`config/credentials.yml.enc`, `config/master.key`, `.kamal/secrets`, `*.pem`, `*.key`), the
`prod`/`production` whole-word heuristic for remote targets, the protected IaC scopes, the
`main`/`master` protection, and the worktree convention. Naming a trusted repo globally would
widen what the agent may do unprompted in *every* repo.

**`autoMode` has no project layer — verified, not assumed.** It is read from user scope and the
`--settings` flag only; a `.claude/settings.json` or `.claude/settings.local.json` declaring it is
silently ignored. Across the tiers that *are* read, arrays merge rather than replace, and
`$defaults` interpolates the shipped built-ins, not the user-scope entries. Reproduce it:

```bash
claude auto-mode config | jq '.environment | length'                              # user scope only
claude --settings '{"autoMode":{"environment":["MARKER"]}}' auto-mode config \
  | jq '.environment | map(select(contains("MARKER"))) | length'                  # 1 — merged in
```

So **per-repo trust context can't be expressed today.** That fails safe — auto mode prompts
*more*, never less — and it stays that way on purpose until the key gains a project scope.
