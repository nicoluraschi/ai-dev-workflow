#!/usr/bin/env python3
"""PreToolUse guard: deny agent writes to the gate state, settings files and the guards' own files.

The gates (audit-guard, uncommitted-on-main, main-context-images, session-hygiene) can each be
silenced by a `.skip` file in the audit state dir. Refusals no longer print that recipe, and this
hook stops the agent from creating one itself: it denies

  - the gate state dir: CLAUDE_AUDIT_STATE_DIR when set, and always ~/.claude/.audit-state;
  - the scanner pointer, ~/.config/ai-workflow/extra-scanner;
  - the extra scanner that pointer names, and its directory (a scanner may read files beside itself);
  - a settings file: any `.claude/settings.local.json`, and any `.claude/settings.json` whose
    content after the edit holds a risky key (`disableAllHooks`, `hooks`, any `env` key, any
    `enabledPlugins` entry);
  - the files behind the `~/.claude` links (hooks and helpers, settings.json, CLAUDE.md, agents,
    commands, each skill link), for Bash and MCP paths;
  - `~/.claude/plugins/` (a plugin's hooks run in every session; under the HOME of the environment
    and the OS home, requested and resolved path, any case): Edit, Write, NotebookEdit and MCP paths
    under it are denied as a guard hook file, and Bash follows the same rule as the hook files
    (reads pass). Claude Code's own writes there are not agent tool calls and are unaffected;
  - a `~/.claude` link (label "a `~/.claude` link"): `<home>/.claude` and `<home>/.claude/skills`
    themselves, as the path or a parent of it for Bash (`rm -rf ~`, `mv ~/.claude x`, `cd ~ && rm -rf
    .claude`; `~/.claude/plans/a.md` is not hit), everything under `<home>/.claude/skills/` (a new
    entry too), the linked entries (`hooks`, `settings.json`, `CLAUDE.md`, `agents`, `commands`)
    for Bash and MCP whether or not they exist (an absent one cannot be planted), and, for
    Edit-family and MCP, a path under skills/ whose first component there is not
    an existing symlink (a path through an existing skill link is block-edits-on-main's);
  - a transcript: `<home>/.claude/projects`, both homes, literal and resolved. Edit-family and MCP
    paths under it are denied unless BOTH the requested and the resolved form lie under
    `<home>/.claude/projects/<p>/memory/` (a `memory` link resolving elsewhere in projects/ is
    denied); Bash has no memory exemption. This is also what stops the agent editing the first `cwd`
    of its transcript, which settings_sources.project_dirs reads (those are hook reads, not agent
    calls, and are unchanged);
  - a nested session without hooks: a Bash segment (raw text, quotes and `bash -c` included) naming
    `claude` (a path to it, `npx @anthropic-ai/claude-code`, a `cli.js`) with `--settings`,
    `--setting-sources`, `--dangerously-skip-permissions`, `--allow-dangerously-skip-permissions`,
    `--permission-mode bypassPermissions`, `--bare`, `--safe-mode`, `--restricted`, `--plugin-dir`,
    `--plugin-url` or `--agents` (`--flag value` or `--flag=value`), or with a `CLAUDE_CONFIG_DIR=`,
    `HOME=` or `CLAUDE_*=` prefix in the same segment; or `claude plugin`/`plugins` followed by
    `install`, `enable`, `i`, or `marketplace` and later `add` (a plugin's hooks would run from then
    on). `claude --version`, `claude -p "x"` and `claude plugin list` pass;
  - the global git config (`~/.gitconfig`, `~/.config/git/config`, both homes, and
    `$XDG_CONFIG_HOME/git/config` when set; a global `core.hooksPath` would run every push
    unguarded): Edit-family and MCP paths are denied, Bash follows the spec's Bash rule, and a
    `git config --global|--system` (any unique prefix: `--gl`, `--sys`) that is not a read (a read
    flag and only passive ones, or `get`/`list`), in a shell's `-c` string or an `eval` too, is
    denied, as is any `git config` the parser cannot follow (behind `timeout`, `xargs`, `find -exec`,
    `sudo`, or a `-c alias.*` holding `config`; shell_writes.OPAQUE), wherever it runs. A command
    pairing a `git` word with a `--global`/`--system` word (or prefix) is denied too unless each
    `git` segment holding one is a literal `git config` read, no `git` runs behind another command,
    and there is no substitution (an alias, GIT_CONFIG_* or `--config-env` can stand for `config`;
    shell_writes.global_scope_hint), and so is any `git <subcommand>` that is not a git builtin
    (`git --list-cmds=builtins`; `submodule`, `bisect`, `mergetool`, `lfs` included): an alias can
    stand for `config` or a shell, and where git reads it from cannot be followed
    (shell_writes.alias_reaches_config).
    `cat ~/.gitconfig` and `git config --global --get x` pass.

Edit, Write and NotebookEdit are judged by the RESOLVED path (symlinked ancestors, `..` and case
variants included, also for a file that does not exist yet); a settings file also by the path as
requested (a leaf symlink). `.claude/settings.json` is judged on the file the edit would leave: a
Write's content, an Edit applied to the current text (`replace_all` honored; an `old_string` that is
absent, or a file that is not a small regular one, is denied), parsed as JSON; text that does not
parse is denied when it names a risky key, escapes decoded. The config repo's `claude/settings.json`
has no `.claude` parent and is not touched; Edit-family on the hook files stays with
block-edits-on-main.py. Bash is judged by TEXT for the state targets: any command
that contains `.audit-state`, the CLAUDE_AUDIT_STATE_DIR name, or a target rendered as an absolute
path, `~/...`, `$HOME/...` or `${HOME}/...`, in any case, after quotes and backslashes are dropped
and `//` and `/./` collapsed. Reads are denied too; the Read and Grep tools stay the way to read these.
No env override. The settings files and the hook files follow the spec's Bash rule instead
(shell_writes.rule): a command naming one, by a path it works out to (a glob, a `cd`, a symlink, any
case) or by text (inside quotes, `bash -c`, an operand with a variable), is denied unless every
segment is a plain read (`cat`, `grep`, `ls`, `find` without `-exec`/`-delete`, ...) with no output
redirect, no `$(`, backtick, `<(`, `>(`, `$'` or escaped whitespace, and no exec option. For the links,
hook-file and transcript classes only (never settings, plugins or the state targets), a segment
`python3 <script>` is a plain read too: `python3` is the exact head word (no env prefix or wrapper, no
`-c`/`-m` before the script, no output redirect) and the first operand, expanded and normalized with
no `..` component, lies under `<home>/.claude/skills/` or the real directory a skill link there
resolves to (skill_script_roots), and nothing the script is given names another
protected path, a transcript excepted (shell_writes.skill_read; the class says so with `skill_roots`
and `skill_args_ok`).

MCP calls (`mcp__*`) are judged by the paths in their input: every string under a key whose name
contains `path` or `file` (any case, at any depth, list elements included), any other string with a
`/`, and any file URL (percent-decoded, read as Node does); a real `scheme://` URL is not a path, but
`a://x` is when an entry named `a:` exists under the cwd or project dir (Bash can plant a symlink
so named). Each path is expanded (`~/`), resolved
against the payload cwd and CLAUDE_PROJECT_DIR when relative, and judged both as requested
(normalized, not resolved) and resolved; either form inside a target denies. If judging raises, the
raw strings of the input are checked for the target names.

The helpers (shell_writes.py, settings_sources.py) are imported in a guard: when one cannot load,
every call is denied with "a guard helper could not load".

SPEED BUMP, NOT A BOUNDARY. Residual: a script written to the scratchpad that touches the state
dir, run by a command that names no target, passes; so do a write reaching the pointer or the
scanner by a cwd-relative path, a glob (`.audit-stat?`), ANSI-C escapes (`$'\\x2e'audit-state`),
renaming a parent directory, and a write through a symlink an earlier command created. This catches drift, not a determined agent.

The silencer is the human's: from the prompt with `!` (see docs/hooks.md for the recipe), never
the agent's. Deny messages name the target class only: never the scanner's path, the pointer's
contents, or the tool input.

Fails OPEN on an unparseable payload. If judging raises, the raw path or command is checked for
the target names before allowing. Stdlib only; shared helpers sit beside the hooks (precedent
public_checkout.py).
"""
import json
import os
import re
import stat
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import settings_sources as ss  # noqa: E402
    import shell_writes as sw  # noqa: E402
except Exception:   # a helper that cannot load (missing, unreadable, broken): main() denies every call
    ss = sw = None

EDIT_TOOLS = {"Edit", "Write", "NotebookEdit"}
# One-line change point: how the human silences a gate (docs/hooks.md uses the same phrase).
SILENCER = "from the prompt with `!`"
STATE, POINTER, SCANNER = "the gate state dir", "the scanner pointer", "the extra scanner"
SETTINGS, HOOKS = "a settings file", "a guard hook file"
LINKS, TRANSCRIPT = "a `~/.claude` link", "a transcript"
NESTED = "a nested session without hooks"
GITCONFIG = "the global git config"
POINTER_MAX = 4096
# A `claude` word (not `.claude`, not `claude-hooks`), `claude-code`, or a `cli.js`.
NESTED_CLAUDE = re.compile(r"(?<![\w.-])(?:claude(?![\w.-])|claude-code(?![\w.-])|cli\.js(?![\w-]))", re.I)
NESTED_FLAGS = re.compile(r"(?<![\w-])(?:--settings|--setting-sources|--dangerously-skip-permissions|"
                          r"--allow-dangerously-skip-permissions|--bare|--safe-mode|--restricted|"
                          r"--plugin-dir|--plugin-url|--agents)(?![\w-])", re.I)
NESTED_BYPASS = re.compile(r"(?<![\w-])--permission-mode(?:=|\s+)['\"]?bypasspermissions", re.I)
NESTED_ENV = re.compile(r"(?<![\w$])(?:HOME|CLAUDE_\w+)=")   # CLAUDE_CONFIG_DIR= is one of CLAUDE_*=


def nested_session(command):
    """True when a segment of the raw command text names `claude` (a path to it, `npx
    @anthropic-ai/claude-code`, a `cli.js`) and a flag that loads other settings or skips hooks or
    permissions (`--flag value` or `--flag=value`), or an env prefix that moves its config or home:
    the session it starts would run without these hooks. Text inside quotes counts (`bash -c`)."""
    for seg in re.split(r"[;&|()\n`]+", str(command or "").replace("\\\n", " ")):
        found = NESTED_CLAUDE.search(seg)
        if not found:
            continue
        if (NESTED_FLAGS.search(seg) or NESTED_BYPASS.search(seg) or NESTED_ENV.search(seg)
                or plugin_change(seg[found.end():])):
            return True
    return False


def plugin_change(after_claude):
    """True when the words after `claude` are `plugin`/`plugins` and later `install`, `enable` or `i`,
    or `marketplace` and later `add`: a plugin's hooks would run in every session from then on."""
    words = [w for w in re.split(r"[\s'\"=]+", after_claude.casefold()) if w]
    for i, word in enumerate(words):
        if word in ("plugin", "plugins"):
            rest = words[i + 1:]
            if any(w in ("install", "enable", "i") for w in rest):
                return True
            if "marketplace" in rest and "add" in rest[rest.index("marketplace") + 1:]:
                return True
    return False


def deny(cls):
    print(
        f"gate-state-guard: this call names {cls}, which the agent may not change. "
        f"Ask the human to change it themselves {SILENCER}. "
        f"To read one, use the Read or Grep tool; to put such text in a PR, use --body-file.",
        file=sys.stderr,
    )
    sys.exit(2)


def deny_unloaded():
    print(
        f"gate-state-guard: a guard helper could not load, so this call is denied. "
        f"Ask the human to restore the hooks directory {SILENCER}.",
        file=sys.stderr,
    )
    sys.exit(2)


def read_pointer(path):
    """The scanner path the pointer names, or None unless the pointer is well formed: a regular
    non-symlink file under 4 KiB with exactly one non-empty line that is an absolute path."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size >= POINTER_MAX:
            return None
        data = os.read(fd, POINTER_MAX).decode("utf-8", "replace")
    except OSError:
        return None
    finally:
        os.close(fd)
    lines = [ln for ln in data.splitlines() if ln.strip()]
    if len(lines) != 1 or "\x00" in lines[0] or not os.path.isabs(lines[0].strip()):
        return None
    return lines[0].strip()


def forms(p):
    """A path in its literal and realpath form."""
    return {p, os.path.realpath(p)}


def targets():
    """[(class, {forms})] for everything the agent may not touch."""
    home = os.path.expanduser("~")
    out = []
    state = {os.path.join(home, ".claude", ".audit-state")}
    if os.environ.get("CLAUDE_AUDIT_STATE_DIR"):
        state.add(os.path.expanduser(os.environ["CLAUDE_AUDIT_STATE_DIR"]))
    out.append((STATE, set().union(*(forms(s) for s in state))))
    pointer = os.path.join(home, ".config", "ai-workflow", "extra-scanner")
    out.append((POINTER, forms(pointer)))
    scanner = read_pointer(pointer)
    if scanner:
        out.append((SCANNER, forms(scanner) | forms(os.path.dirname(scanner))))
    return out


LINKED = ("hooks", "settings.json", "CLAUDE.md", "agents", "commands")   # ~/.claude entries linked into the config repo


def settings_classes():
    """(settings.local.json, settings.json): a settings file wherever it lives, found by its last
    two path components. The config repo's own `claude/settings.json` has no `.claude` parent."""
    return (sw.Protected(SETTINGS, tails=((".claude", "settings.local.json"),), names=("settings.local.json",)),
            sw.Protected(SETTINGS, tails=((".claude", "settings.json"),), names=(".claude/settings.json",)))


def homes():
    """The HOME of the environment and the OS home (they differ when HOME is overridden)."""
    return {os.path.expanduser("~"), ss.home()}


def skill_dirs():
    """`<home>/.claude/skills` as written (not resolved), for both homes: where a skill script runs."""
    return tuple(os.path.join(h, ".claude", "skills") for h in homes())


def skill_script_roots():
    """Where a `python3 <script>` read may run from: `skill_dirs()` plus the real directory each
    existing skill link resolves to, so a skill script reads the same by either spelling. Only for
    `skill_roots`: planted_skill keeps `skill_dirs()`, or every real skill file would read as planted."""
    real = set()
    for d in skill_dirs():
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        for n in entries:
            link = os.path.join(d, n)
            if os.path.islink(link):   # the target as the link spells it, and fully resolved
                real |= {os.path.normpath(os.path.join(d, os.readlink(link))), os.path.realpath(link)}
    return skill_dirs() + tuple(sorted(real))


def hook_file_class():
    """The files behind the `~/.claude` links, as realpaths: the hooks and helpers, settings.json,
    CLAUDE.md, agents, commands and each skill link, under both the HOME of the environment and the
    OS home. Edit-family there stays block-edits-on-main's job; Bash and MCP paths are judged here."""
    links = set()
    for h in {os.path.expanduser("~"), ss.home()}:
        claude = os.path.join(h, ".claude")
        links |= {os.path.join(claude, n) for n in LINKED if os.path.lexists(os.path.join(claude, n))}
        try:
            skills = os.listdir(os.path.join(claude, "skills"))
        except OSError:
            skills = []
        links |= {os.path.join(claude, "skills", n) for n in skills
                  if os.path.islink(os.path.join(claude, "skills", n))}
    real = {os.path.realpath(link) for link in links}
    # Roots: the real paths and the link paths themselves (a spelling through a link that no longer
    # resolves, a glob over the link names). Names: as the agent may write them in a quoted string.
    return sw.Protected(HOOKS, roots=real | links, names=[r for p in real | links for r in renderings(p)],
                        skill_roots=skill_script_roots())


def plugins_class():
    """`<home>/.claude/plugins`, under both the HOME of the environment and the OS home, literal and
    resolved: a plugin's hooks run in every session, so its files are guard hook files. Unlike the
    linked hook files, Edit-family is judged here too (block-edits-on-main.py does not cover it)."""
    roots = set()
    for h in {os.path.expanduser("~"), ss.home()}:
        roots |= forms(os.path.join(h, ".claude", "plugins"))
    return sw.Protected(HOOKS, roots=roots, names=[r for p in roots for r in renderings(p)])


def links_class():
    """`<home>/.claude` and `<home>/.claude/skills`, both homes, literal and resolved: the path itself
    or a parent of it hits (`rm -rf ~`, `mv ~/.claude x`), a path beside or under `.claude` does not
    (memory, plans, plugins keep their own rules); everything under `skills/` hits, a new entry
    included. The linked entries (`hooks`, `settings.json`, ...) are roots here whether or not they
    exist, so an absent one cannot be planted; hook_file_class adds their real paths."""
    claude = {os.path.join(h, ".claude") for h in homes()}
    skills = {os.path.join(c, "skills") for c in claude}
    ancestors = set().union(*(forms(p) for p in claude | skills))
    roots = set().union(*(forms(p) for p in skills | {os.path.join(c, n) for c in claude for n in LINKED}))
    return sw.Protected(LINKS, roots=roots, names=[r for p in roots for r in renderings(p)],
                        ancestors=ancestors, whole_names=[r for p in ancestors for r in renderings(p)],
                        skill_roots=skill_script_roots())


def transcripts_class():
    """`<home>/.claude/projects`, both homes, literal and resolved: the session transcripts (and the
    memory dirs beside them, which Bash may not write either; Edit-family and MCP may, see
    transcript_denied)."""
    roots = set().union(*(forms(os.path.join(h, ".claude", "projects")) for h in homes()))
    return sw.Protected(TRANSCRIPT, roots=roots, names=[r for p in roots for r in renderings(p)],
                        skill_roots=skill_script_roots(), skill_args_ok=True)   # a skill script may read them (AC 18)


def gitconfig_class():
    """`~/.gitconfig` and `~/.config/git/config` under both homes, and `$XDG_CONFIG_HOME/git/config`
    when set, literal and resolved: a global `core.hooksPath` there would run every push unguarded."""
    paths = {os.path.join(h, f) for h in homes() for f in (".gitconfig", os.path.join(".config", "git", "config"))}
    if os.environ.get("XDG_CONFIG_HOME"):
        paths.add(os.path.join(os.environ["XDG_CONFIG_HOME"], "git", "config"))
    roots = set().union(*(forms(p) for p in paths))
    return sw.Protected(GITCONFIG, roots=roots, names=[r for p in roots for r in renderings(p)])


def file_classes():
    """[Protected] for the path classes beyond the state targets: Bash and MCP judge a path against
    these; Edit-family judges the settings.local.json, plugins and global git config classes outright
    and settings.json on the file the edit leaves."""
    return [*settings_classes(), hook_file_class(), plugins_class(), links_class(), gitconfig_class()]


def bash_classes():
    """file_classes plus the transcripts, which MCP judges apart (a memory file may be written)."""
    return [*file_classes(), transcripts_class()]


def planted_skill(form):
    """`form` (a requested or a resolved path) is under a `skills/` dir and its first component there
    is not an existing symlink, or it is the skills dir or that entry itself: a new or planted skill.
    A path through an existing skill link stays block-edits-on-main's job."""
    roots = set().union(*(forms(s) for s in skill_dirs()))
    for root in roots:
        base = root.rstrip(os.sep)
        if form.casefold().startswith(base.casefold() + os.sep):
            parts = [c for c in form[len(base):].split(os.sep) if c]
            return len(parts) < 2 or not os.path.islink(os.path.join(form[:len(base)], parts[0]))
    # The dir itself, or a path under it only by inode (a symlinked ancestor): no entry to look at.
    return any(sw.under(form, r) for r in roots)


def transcript_denied(forms_):
    """Some form (requested, resolved) is under `<home>/.claude/projects/` and not under a project's
    `memory/` dir. Both forms must sit in `memory/`, so a `memory` link that resolves elsewhere in
    projects/ is denied, and one that resolves outside projects/ is not a transcript at all."""
    roots = set().union(*(forms(os.path.join(h, ".claude", "projects")) for h in homes()))
    for form in forms_:
        if not any(sw.under(form, r) for r in roots):
            continue
        for r in roots:
            base = r.rstrip(os.sep).casefold()
            if form.casefold().startswith(base + os.sep):
                parts = [c for c in form.casefold()[len(base):].split(os.sep) if c]
                if len(parts) >= 3 and parts[1] == "memory":
                    break
        else:
            return True
    return False


def result_text(tool, ti, resolved):
    """The text of the file at `resolved` after the edit, or None when it cannot be known: a Write
    leaves its `content`; an Edit applies `old_string` -> `new_string` to the current text
    (`replace_all` honored, a missing file reads as empty, an absent `old_string` is unknown);
    anything else, or a file that is not a small regular one, is unknown."""
    if tool == "Write":
        content = ti.get("content")
        return content if isinstance(content, str) else None
    if tool != "Edit":
        return None
    old, new = ti.get("old_string"), ti.get("new_string")
    current = ss.read_settings(resolved)
    if not isinstance(old, str) or not isinstance(new, str) or current is ss.UNREADABLE:
        return None
    text = current or ""
    if old == "":
        return new if text == "" else None
    if old not in text:
        return None
    return text.replace(old, new) if ti.get("replace_all") is True else text.replace(old, new, 1)


def risky_result(tool, ti, resolved):
    """The edit would leave a risky settings file, or one nobody can read the result of."""
    text = result_text(tool, ti, resolved)
    return text is None or bool(ss.risky(text))


def judge_edit(ti, cwd=None, tool=None):
    """Judged on the requested path (expanded, normalized) and on the resolved one: a symlinked
    ancestor shows in the second, a leaf symlink in the first."""
    p = ti.get("file_path") or ti.get("notebook_path") or ""
    if not p:
        return None
    full = os.path.join(cwd if isinstance(cwd, str) and cwd else os.getcwd(), os.path.expanduser(p))
    forms_ = (os.path.normpath(full), os.path.realpath(full))
    for cls, fs in targets():
        if any(sw.under(forms_[1], f) for f in fs):
            return cls
    if any(plugins_class().hits(f) for f in forms_):
        return HOOKS
    if any(gitconfig_class().hits(f) for f in forms_):
        return GITCONFIG
    local, project = settings_classes()
    if any(local.hits(f) for f in forms_):
        return SETTINGS
    if any(project.hits(f) for f in forms_) and risky_result(tool, ti, forms_[1]):
        return SETTINGS
    if any(planted_skill(f) for f in forms_):
        return LINKS
    if transcript_denied(forms_):
        return TRANSCRIPT
    return None


def renderings(p):
    """A path as the agent might write it: absolute, ~/..., $HOME/..., ${HOME}/..."""
    out = {p}
    for home in forms(os.path.expanduser("~")):
        if p == home or p.startswith(home.rstrip("/") + "/"):
            rest = p[len(home):]
            out |= {"~" + rest, "$HOME" + rest, "${HOME}" + rest}
    return out


def judge_bash(ti, cwd=None):
    """The state targets by text, reads included; then, given a cwd, the path classes by the spec §3
    rule (a command naming one is denied unless every segment is a plain read)."""
    cmd = sw.normalize(ti.get("command"))
    if ".audit-state" in cmd or "claude_audit_state_dir" in cmd:
        return STATE
    if nested_session(ti.get("command")):
        return NESTED
    for cls, fs in targets():
        for f in fs:
            if any(sw.normalize(r) in cmd for r in renderings(f)):
                return cls
    if cwd is not None:
        if any(w.scope for w in sw.git_config_writes(ti.get("command") or "", cwd)) \
                or sw.global_scope_hint(ti.get("command") or ""):
            return GITCONFIG   # `git config --global|--system` that is not a read, or one it cannot follow
        return sw.rule(ti.get("command") or "", cwd, bash_classes())
    return None


def judge_mcp(data):
    """An MCP call is judged on each path string of its input, against the payload cwd and the
    project dir for a relative one, both as requested (expanded, normalized) and resolved."""
    tg, classes = targets(), file_classes()
    for requested, resolved in sw.mcp_forms(data.get("tool_input"), data.get("cwd"),
                                            os.environ.get("CLAUDE_PROJECT_DIR")):
        for form in (requested, resolved):
            for cls, fs in tg:
                if any(sw.under(form, f) for f in fs):
                    return cls
            for cls in classes:
                if cls.hits(form):
                    return cls.label
        if transcript_denied((requested, resolved)):
            return TRANSCRIPT
    return None


def judge(data):
    ti = data.get("tool_input") or {}
    tool = data.get("tool_name")
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd") else os.getcwd()
    if tool in EDIT_TOOLS:
        return judge_edit(ti, cwd, tool)
    if tool == "Bash":
        return judge_bash(ti, cwd)
    if isinstance(tool, str) and tool.startswith("mcp__"):
        return judge_mcp(data)
    return None


def raw_hit(data):
    """Fallback when judging raised: name checks on the raw text first, then the text check against
    every configured target (which reads the pointer; if that raises too, the name checks stand)."""
    ti = data.get("tool_input") or {}
    if isinstance(data.get("tool_name"), str) and data["tool_name"].startswith("mcp__"):
        text = sw.normalize(" ".join(s for s, _ in sw.walk_strings(ti)))   # every string of the input
    else:
        text = sw.normalize(ti.get("file_path") or ti.get("notebook_path") or ti.get("command"))
    if ".audit-state" in text or "claude_audit_state_dir" in text:
        return STATE
    if "ai-workflow/extra-scanner" in text:
        return POINTER
    if nested_session(ti.get("command")):
        return NESTED
    try:
        for cls in bash_classes():   # every path class, by the names that appear in the text
            if cls.named_in(text):
                return cls.label
    except Exception:
        pass
    if "settings.local.json" in text:
        return SETTINGS
    try:
        return judge_bash({"command": text})   # every configured target, by text
    except Exception:
        return None


def main():
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            sys.exit(0)
    except SystemExit:
        raise
    except Exception:
        sys.exit(0)

    if sw is None or ss is None:
        deny_unloaded()
    try:
        cls = judge(data)
    except Exception:
        try:
            cls = raw_hit(data)
        except Exception:
            cls = None
    if cls:
        deny(cls)
    sys.exit(0)


if __name__ == "__main__":
    main()
