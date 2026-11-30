#!/usr/bin/env python3
"""PreToolUse guard: nothing private reaches GitHub text of the public repo.

Bash, in a public checkout (see public_checkout.py: the clone named in
~/.config/ai-workflow/public-repo, its worktrees, or an origin that is the public repo), or when
-R/--repo, a URL, an API path or GH_REPO names the public repo. Deny by default: a gh call that
is not read-only (view, list, status, diff, checks, `gh api` GET with no body fields) has all its
text (titles, bodies, subjects, descriptions, comments, notes, label and branch names, every
argument, and the files behind --body-file, -F, --notes-file, --input, release assets and gist
files) sent through `scripts/privacy-check --private --stdin` of the configured public clone.
Denied on a hit or a non-zero exit, on a form whose text cannot be resolved ($(...), backticks,
$VAR, heredocs, `-` as a file, `bash -c`, a gh behind a pipe, `;`, `&&`, `||`, a subshell or a
wrapper, a script run from the public checkout that contains gh) and on a gh write it has no
extractor for. Run each gh call on its own, with its text inline or in a file.

Everywhere, public or not: Write/Edit/NotebookEdit, Bash redirections, rm, mv, cp, ln, tee and
touch aimed at ~/.config/ai-workflow/ are denied, and in a public checkout so is writing
lefthook-local.yml (it could switch the pre-push guard off). Any Bash whose text names the config
dir (inside quotes, $(...), backticks or a -c string too; any path component that is or globs to
`ai-workflow`) is denied when the command holds a backtick, $', a heredoc, parentheses, braces or
escaped whitespace, and otherwise unless each segment naming it is a bare plain read (cat, grep,
ls, find without -exec/-delete, ... with no wrapper, path or env prefix and no output redirect).
Comments are dropped the way bash does (`#` at a word start), not the way shlex does. A backstop for a prompt-injected model, not a
sandbox: the human edits those files by hand.

MCP calls (`mcp__*`): every path in the tool input (a string under a key whose name contains `path`
or `file`, any other string with a `/`, a file URL (a real `scheme://` URL is not a path, unless an
entry named like the scheme, a symlink Bash planted, exists under a directory it resolves against);
relative ones against the payload cwd and CLAUDE_PROJECT_DIR) under ~/.config/ai-workflow/,
requested or resolved, is denied.

A public checkout's git plumbing, from any cwd (spec 2026-11-public-split-guard-gaps AC 20): for the
configured clone, its worktrees, and the checkout holding any path a call names (walked up to its
`.git` dir or gitfile) that public_checkout accepts, the protected set is `config*`, `hooks/`,
`info/` and `worktrees/` of its `--git-dir` and `--git-common-dir`, the gitfile,
`scripts/pre-push`, `scripts/privacy-check`, `scripts/check-links`, `.privacy-allow`, any
`lefthook*` file and `.github/workflows/`, plus `commondir` and `gitdir` (they point git at another
config), any case, literal and resolved. Edit-family and MCP paths there are denied; Bash follows
the spec's §3 rule (shell_writes.rule: denied unless every segment is a plain read; a folder
holding one removed or moved hits; a shell's `-c` string or an `eval` is judged again; a glob in
the checkout part of a path is matched), and a `git config` that is not a read (a read flag and
only passive ones, or `get`/`list`; option prefixes count) is denied when its repo (`-C`,
`--git-dir`, GIT_DIR, GIT_COMMON_DIR, inline, exported or after `env`, the cwd) is public or its
`--file` is in the set; one whose repo or file a variable hides, or that git runs behind
`timeout`, `xargs`, `find -exec`, `sudo` or a `-c alias.*` (shell_writes.OPAQUE), is denied while a
public checkout is in reach. Every git call of a run shares one 5 s deadline and at most 32
checkouts are judged; past either, the call is denied. The same paths in a private repo stay
writable.

Everything else is allowed silently. Inside the guarded cases any internal error denies; a payload
this hook cannot read is allowed. The tokenizer, the MCP walk and the plain-read test live in
shell_writes.py, beside public_checkout.py; when either helper cannot load, every call is denied
with "a guard helper could not load".
"""
import fnmatch
import glob
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import public_checkout as pcx  # noqa: E402
    import shell_writes as sw  # noqa: E402
    from shell_writes import (  # noqa: E402
        CD_COMMANDS, WRAPPERS, bare_cd, build_segments, normalize, plain_read, strip_comments)
except Exception:   # a helper that cannot load (missing, unreadable, broken): main() denies every call
    pcx = sw = None

READ_VERBS = {"view", "list", "status", "diff", "checks"}
TEXT_GROUPS = {"pr", "issue", "release", "gist", "label", "discussion"}
TEXT_REPO_VERBS = {"create", "edit", "fork", "rename"}
UPLOAD_GROUPS = {"release", "gist"}
KNOWN_GROUPS = TEXT_GROUPS | {"repo", "run", "workflow", "project", "auth", "cache", "secret",
                              "variable", "ruleset", "codespace", "org", "ssh-key", "gpg-key",
                              "extension", "search", "browse", "config", "alias", "attestation"}
# Flags whose value is text, not a file operand.
TEXT_VALUE_FLAGS = {"-t", "--title", "-n", "--notes", "-d", "--description", "--desc", "-b", "--body",
                    "-m", "--message", "--subject", "-c", "--comment", "-l", "--label",
                    "--add-label", "--remove-label", "-a", "--assignee", "--add-assignee",
                    "--remove-assignee", "-R", "--repo", "--target", "--tag", "--head", "--base",
                    "-B", "-H", "--milestone", "-p", "--project", "-r", "--reviewer",
                    "--notes-start-tag", "--discussion-category", "--filename", "-f", "--homepage"}
FILE_FLAGS = {"--body-file", "-F", "--notes-file", "--input"}
API_BODY_FLAGS = {"-f", "-F", "--field", "--raw-field"}
API_VALUE_FLAGS = {"-H", "--header", "-q", "--jq", "-t", "--template", "--hostname", "--cache",
                   "-p", "--preview"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
INTERPRETERS = SHELLS | {"python", "python3", "node", "ruby", "perl"}
CONFIG_WRITERS = {"rm", "mv", "cp", "ln", "tee", "touch"}
GH_WORD = re.compile(r"(?<![\w./-])gh(?![\w-])")
LEFTHOOK_LOCAL = re.compile(r"^\.?lefthook-local\.(ya?ml|json|toml)$")
SUBSTITUTION = re.compile(r"\$\(|`|<\(|>\(|<<")
MAX_FILE = 5_000_000
PLUMBING = "the public checkout's git plumbing"
GUARDED = [False]  # set once a guarded case applies; an error after that denies


class Deny(Exception):
    pass


class Unresolvable(Deny):
    def __init__(self, what):
        super().__init__(
            f"public-text-guard: {what}, so its text cannot be resolved and checked. Run this gh "
            "call on its own, with its text inline or in a file passed to --body-file.")


def emit_deny(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))
    sys.exit(0)


# --- config dir and lefthook-local ---------------------------------------------------------------

def config_dir():
    return pcx.config_dir()


def protected_roots():
    """The config dir, plus the resolved target of every entry in it: a link there points at the
    real file, and writing the real file changes what the guards trust."""
    base = config_dir()
    roots = {os.path.normpath(base), os.path.realpath(base)}
    try:
        names = os.listdir(base)
    except OSError:
        names = []
    roots |= {os.path.realpath(os.path.join(base, n)) for n in names}
    return roots


def under_config(path):
    cands = {os.path.normpath(path).casefold(), os.path.realpath(path).casefold()}  # disk ignores case
    roots = {r.casefold() for r in protected_roots()}
    return any(c == r or c.startswith(r + os.sep) for c in cands for r in roots)


def expand(token, cwd):
    home = os.path.expanduser("~")
    token = token.replace("${HOME}", home).replace("$HOME", home)
    if "$" in token:
        return None
    return os.path.join(cwd, os.path.expanduser(token))


def existing_parent(path):
    d = os.path.dirname(path)
    while d and not os.path.isdir(d):
        d = os.path.dirname(d)
    return d or "/"


def config_denial(path):
    return (f"public-text-guard: {path} is under {config_dir()}, which holds the trusted "
            "public-repo, denylist and login lists. Edit it by hand (`! ...`), not through the agent.")


def lefthook_local_denial():
    return ("public-text-guard: lefthook-local.yml could switch the public repo's pre-push guard "
            "off; do not write it from the agent.")


def check_edit(ti, cwd):
    path = ti.get("file_path") or ti.get("notebook_path")
    if not isinstance(path, str) or not path:
        return
    full = os.path.join(cwd, os.path.expanduser(path))
    if under_config(full):
        raise Deny(config_denial(full))
    if LEFTHOOK_LOCAL.match(os.path.basename(full)) and pcx.is_public(existing_parent(full)):
        raise Deny(lefthook_local_denial())
    check_plumbing_paths([(os.path.normpath(full), os.path.realpath(full))], cwd)


# --- public checkout plumbing (spec AC 20) -------------------------------------------------------

# `commondir` and `gitdir` point git at another config and hooks dir (5s round 1).
GIT_DIR_ROOTS = ("hooks", "info", "worktrees", "config", "commondir", "gitdir")   # and config* (a prefix)
TOP_ROOTS = ("scripts/pre-push", "scripts/privacy-check", "scripts/check-links", ".privacy-allow",
             ".github/workflows", "lefthook.yml", "lefthook-local.yml", ".lefthook.yml")
LEFTHOOK_STEMS = ("lefthook", ".lefthook")                    # any lefthook* file in the checkout
PATH_TOKEN = re.compile(r"[^\s;&|<>()'\"`=]+")
PLUMBING_BUDGET = 5.0   # seconds for every git call of one hook run; the hook's own timeout is 10 s
PLUMBING_CAP = 32       # checkouts judged in one hook run
_plumbing_deadline = []


def bounded(fn, *args):
    """fn(*args) within the run's one deadline. A call that outruns it, or raises, denies: a hook
    that times out would let the call through."""
    if not _plumbing_deadline:
        _plumbing_deadline.append(time.monotonic() + PLUMBING_BUDGET)
    box = []
    t = threading.Thread(target=lambda: box.append(fn(*args)), daemon=True)
    t.start()
    t.join(max(0.0, _plumbing_deadline[0] - time.monotonic()))
    if t.is_alive() or not box:
        raise Deny(plumbing_denial())
    return box[0]


def configured_worktrees(configured):
    """The worktrees of the configured clone (itself included) that still exist; one git lists as
    `prunable`, or whose dir is gone, is skipped (it would make every call deny)."""
    listing = bounded(pcx._git, configured, "worktree", "list", "--porcelain") or ""
    out = set()
    for block in listing.split("\n\n"):
        lines = block.splitlines()
        path = next((ln[len("worktree "):] for ln in lines if ln.startswith("worktree ")), None)
        if path and os.path.isdir(path) and not any(ln.startswith("prunable") for ln in lines):
            out.add(os.path.realpath(path))
    return out


def plumbing_denial():
    return ("public-text-guard: this call changes the public checkout's git plumbing (its git dir, "
            "guard scripts, lefthook files or workflows), which keeps its pushes guarded. Ask the "
            "human to do it with `! ...`.")


def checkout_of(path):
    """The nearest directory at or above `path` holding a `.git` dir or gitfile, or None."""
    d = path
    while True:
        if os.path.isdir(d) and os.path.lexists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def path_renderings(p):
    """A path as the agent might write it: absolute, ~/..., $HOME/..., ${HOME}/..."""
    out = {p}
    for home in {os.path.expanduser("~"), os.path.realpath(os.path.expanduser("~"))}:
        if p.startswith(home.rstrip("/") + "/"):
            rest = p[len(home):]
            out |= {"~" + rest, "$HOME" + rest, "${HOME}" + rest}
    return out


def plumbing_class(top):
    """The protected set of the public checkout at `top` (spec AC 20): in its `--git-dir` and
    `--git-common-dir`, `config*`, `hooks/`, `info/`, `worktrees/`; the gitfile; the guard
    scripts, `.privacy-allow`, any `lefthook*` file and `.github/workflows/`. Literal and resolved,
    any case. Each root is an ancestor too: removing or moving a folder holding one hits."""
    out = pcx._git(top, "rev-parse", "--git-dir", "--git-common-dir")
    if not out:
        return None
    dirs = {os.path.normpath(os.path.join(top, d)) for d in out.splitlines() if d}
    dirs |= {os.path.realpath(d) for d in dirs}
    tops = {top, os.path.realpath(top)}
    roots = {os.path.join(d, n) for d in dirs for n in GIT_DIR_ROOTS}
    roots |= {os.path.join(t, n) for t in tops for n in TOP_ROOTS}
    roots |= {os.path.join(t, ".git") for t in tops if os.path.isfile(os.path.join(t, ".git"))}
    prefixes = {(d, "config", False) for d in dirs} | {(t, s, True) for t in tops for s in LEFTHOOK_STEMS}
    names = {r for p in roots for r in path_renderings(p)}
    prefix_names = {r for d in dirs for r in path_renderings(os.path.join(d, "config"))}
    prefix_names |= {r for t in tops for s in LEFTHOOK_STEMS for r in path_renderings(os.path.join(t, s))}
    return sw.Protected(PLUMBING, roots=roots, names=names, ancestors=roots, prefixes=prefixes,
                        prefix_names=prefix_names)


def plumbing_classes(paths):
    """A Protected per public checkout the call can reach: the configured clone and its worktrees,
    and the checkout holding each of `paths` (the cwd among them) when public_checkout says so."""
    known, found = set(), set()
    configured = pcx.configured_path()
    if configured:
        known = configured_worktrees(configured)
    for p in paths:
        for form in {os.path.normpath(p), os.path.realpath(p)}:
            top = checkout_of(form)
            if top:
                found.add(os.path.realpath(top))
    if len(known | found) > PLUMBING_CAP:
        raise Deny(plumbing_denial())   # too many to judge within the hook's time
    classes = []
    for top in sorted(known | found):
        if top in known or bounded(pcx.is_public, top):
            GUARDED[0] = True  # a public checkout to judge: an error from here on denies
            cls = bounded(plumbing_class, top)
            if cls is None:
                raise Deny(plumbing_denial())   # public, but its git dirs cannot be read
            classes.append(cls)
    return classes


def plumbing_hit(paths):
    """Some path (absolute, no glob) is in the plumbing of the public checkout holding it."""
    return any(cls.hits(f) for cls in plumbing_classes(paths) for f in paths)


def check_plumbing_paths(forms_, cwd):
    """Edit-family and MCP: a (requested, resolved) pair inside a public checkout's plumbing."""
    if plumbing_hit([f for pair in forms_ for f in pair]):
        raise Deny(plumbing_denial())


def check_bash_plumbing(command, cwd, depth=0):
    """The spec §3 rule over each reachable public checkout's plumbing (the `-c` string of a shell
    or an `eval` judged again in its own cwd), and `git config` writes that reach one (`-C`,
    `--git-dir`, `--file`, GIT_DIR, GIT_COMMON_DIR, the cwd). A write whose repo or file a variable
    hides, or one the parser cannot follow (sw.OPAQUE), is denied while a public checkout is
    configured or in reach. A glob in the checkout part of a path is matched to find checkouts."""
    try:
        segs = build_segments(command, cwd)[0]
    except ValueError:
        segs = []
    paths = {cwd}
    for tok in set(PATH_TOKEN.findall(command)):
        for base in {cwd} | {s.cwd for s in segs}:
            full = sw.expand(tok, base)
            if not full or len(full) > sw.MAX_PATH or "\x00" in full:
                continue
            parts = full.split(os.sep)
            first = next((i for i, c in enumerate(parts) if set(c) & sw.GLOB_CHARS), None)
            if first is None:
                paths.add(full)
                continue
            paths.add(os.sep.join(parts[:first]) or os.sep)
            matches = sw.glob_matches(os.sep.join(parts[:first + 1]))
            if matches is None:
                raise Deny(plumbing_denial())   # a glob too large to follow
            paths.update(matches)
    classes = plumbing_classes(sorted(paths))
    if classes and sw.rule(command, cwd, classes):
        raise Deny(plumbing_denial())
    if depth < 3:
        for s in segs:
            payload = sw.shell_payload(s.head_words)
            if payload:
                check_bash_plumbing(payload, s.cwd, depth + 1)
    if depth:
        return   # git_config_writes follows the `-c` strings itself
    for w in sw.git_config_writes(command, cwd):
        if w.file is not None:
            unknown, hit = w.file == sw.UNKNOWN, w.file != sw.UNKNOWN and plumbing_hit(
                [os.path.normpath(w.file), os.path.realpath(w.file)])
        elif w.scope in (None, sw.OPAQUE):
            unknown = sw.UNKNOWN in w.repos
            hit = any(r != sw.UNKNOWN and bounded(pcx.is_public, r) for r in w.repos)
        else:
            continue   # --global / --system: gate-state-guard's global git config class
        if hit or (unknown and classes):
            raise Deny(plumbing_denial())


# --- MCP paths -----------------------------------------------------------------------------------

def mcp_denial():
    return ("public-text-guard: an MCP path in this call is under ~/.config/ai-workflow/, which holds "
            "the trusted public-repo, denylist and login lists. Edit it by hand (`! ...`), not "
            "through the agent.")


def check_mcp(ti, cwd):
    """Each path of an MCP input (shell_writes.mcp_forms), a relative one against the payload cwd
    and the project dir; the config-dir check judges the requested and the resolved form."""
    for requested, resolved in sw.mcp_forms(ti, cwd, os.environ.get("CLAUDE_PROJECT_DIR")):
        GUARDED[0] = True  # a path to judge: an error from here on denies
        if under_config(requested) or under_config(resolved):
            raise Deny(mcp_denial())
        check_plumbing_paths([(requested, resolved)], cwd)


# --- Bash: config dir ----------------------------------------------------------------------------

# Forms whose effect the segment model cannot see: substitutions, subshells, groups, functions, zsh
# glob qualifiers, brace expansion, ANSI-C quotes, heredocs. Any of them in a command naming the
# config dir denies it; the last two also defeat comment stripping, so the raw text is searched.
RAW_UNSAFE = ("`", "$'", "<<", "(", ")", "{", "}")
CONFIG_NAME = "ai-workflow"
GLOB_CHARS = set("*?[")


def config_renderings():
    """Every protected root as the agent might write it: absolute, ~/..., $HOME/..., ${HOME}/..."""
    homes = {os.path.expanduser("~"), os.path.realpath(os.path.expanduser("~"))}
    out = set()
    for root in protected_roots():
        out.add(root)
        for home in homes:
            if root.startswith(home.rstrip("/") + "/"):
                rest = root[len(home):]
                out |= {"~" + rest, "$HOME" + rest, "${HOME}" + rest}
    return {normalize(r) for r in out}


def names_config(text, renderings):
    """A rendering of a protected root, or any path component that is, or globs to, the config
    dir's name (`.../x/../ai-workflow`, `ai-work*`, `ai-workflow{,}`, a bare name after a `cd`)."""
    t = normalize(re.sub(r"\$(?=['\"])", "", str(text or "")))  # ai-work$'flow' -> ai-workflow
    if any(re.search(re.escape(r) + r"(?![\w.-])", t) for r in renderings):
        return True
    # As written ({ai-workflow,foo} lists the name) and with brace groups collapsed (ai-work{flow,}
    # globs to it).
    for form in (t, re.sub(r"\{[^{}]*\}", "*", t)):
        for part in re.split(r"[/\s;|&()<>`{},=:]+", form):
            literal = "".join(c for c in part if c not in GLOB_CHARS)
            if part == CONFIG_NAME or (GLOB_CHARS & set(part) and len(literal) >= 3
                                       and fnmatch.fnmatchcase(CONFIG_NAME, part)):
                return True
    return False


def check_config_raw(command, segs):
    """Spec 2026-11-public-split-guard-gaps §3: a command whose raw text names the config dir --
    inside quotes, `$(...)`, backticks or a `-c` string too -- is denied unless every segment naming
    it is a plain read. A speed bump against drift, not a parser of bash."""
    renderings = config_renderings()
    if any(u in command for u in RAW_UNSAFE) or re.search(r"\\\s", command):
        if names_config(command, renderings):  # unstripped: stripping is unreliable here
            raise Deny(config_denial("a path in this command"))
        return
    if not names_config(strip_comments(command), renderings):
        return
    naming = [s for s in segs
              if names_config(" ".join(s.words + [t for _, t in s.redirs]
                                       + [f"{k}={v}" for k, v in s.env.items()]), renderings)]
    # Every segment, not only the naming ones: an earlier `export PATH=...` or `hash cat=...`, or a
    # later `| xargs rm`, changes what the read does.
    if not naming or not all(plain_read(s) or bare_cd(s) for s in segs):
        raise Deny(config_denial("a path in this command"))


_iglob = glob.iglob
GLOB_BUDGET = 2.0      # seconds for all globs of one call; the hook's own timeout is 10 s
GLOB_CAP = 10000       # matches per glob
_glob_deadline = []


def with_matches(full):
    """The path, plus what it matches when it is a glob (`rm -rf ~/.config/*` reaches the dir).
    A glob that outruns the budget or the cap denies: a timed-out hook would let the command run."""
    if not full:
        return []
    if not GLOB_CHARS & set(full):
        return [full]
    if not _glob_deadline:
        _glob_deadline.append(time.monotonic() + GLOB_BUDGET)
    found = []

    def walk():
        try:
            for i, m in enumerate(_iglob(full)):
                if i >= GLOB_CAP:
                    found.append(None)
                    return
                found.append(m)
        except Exception:
            found.append(None)  # an error is no decision: deny, as everywhere in this hook
    t = threading.Thread(target=walk, daemon=True)
    t.start()
    t.join(max(0.0, _glob_deadline[0] - time.monotonic()))
    if t.is_alive() or None in found:
        raise Deny(config_denial("a glob too large to check in this command"))
    return [full] + found


def above_config(path):
    """A folder holding a protected root (`rm -rf ~/.config`, `mv ~/.config x`)."""
    cands = {os.path.normpath(path).rstrip(os.sep).casefold(),
             os.path.realpath(path).rstrip(os.sep).casefold()}  # the macOS disk ignores case
    return any(r.casefold().startswith(c + os.sep) for c in cands for r in protected_roots())


def check_bash_config(segs):
    for seg in segs:
        for op, target in seg.redirs:
            if ">" in op:
                full = expand(target, seg.cwd) if target else None
                for match in with_matches(full):
                    if under_config(match) or above_config(match):
                        raise Deny(config_denial(match))
                if full and LEFTHOOK_LOCAL.match(os.path.basename(full)) \
                        and pcx.is_public(existing_parent(full)):
                    raise Deny(lefthook_local_denial())
        if seg.head in CONFIG_WRITERS:
            for arg in seg.head_words[1:]:
                full = expand(arg, seg.cwd)
                for match in with_matches(full):
                    if under_config(match) or above_config(match):
                        raise Deny(config_denial(match))
                if full and LEFTHOOK_LOCAL.match(os.path.basename(full)) \
                        and pcx.is_public(existing_parent(full)):
                    raise Deny(lefthook_local_denial())


# --- Bash: gh ------------------------------------------------------------------------------------

def read_file(path, cwd):
    if path == "-":
        raise Unresolvable("`-` (stdin) as a file")
    full = os.path.join(cwd, os.path.expanduser(path))
    try:
        st = os.stat(full)
        if not stat.S_ISREG(st.st_mode):  # a FIFO or device would block or never end
            raise Unresolvable(f"the file {path} is not a regular file")
        if st.st_size > MAX_FILE:
            raise Unresolvable(f"the file {path} is too large to check")
        with open(full, "rb") as f:
            data = f.read()
    except OSError:
        raise Unresolvable(f"the file {path} cannot be read")
    try:
        if b"\0" in data:
            raise ValueError
        return data.decode("utf-8")
    except ValueError:
        raise Unresolvable(f"the file {path} is not UTF-8 text")


def positionals(args, limit=2):
    pos, i = [], 0
    while i < len(args) and len(pos) < limit:
        tok = args[i]
        if tok in ("-R", "--repo", "--hostname"):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        pos.append(tok)
        i += 1
    return pos


def classify_api(args, cwd):
    method, has_body, texts, i = None, False, [], 0
    while i < len(args):
        tok = args[i]
        name, eq, inline = tok.partition("=") if tok.startswith("--") else (tok, "", "")
        value = inline if eq else None
        if not tok.startswith("--") and tok[:2] in API_BODY_FLAGS | {"-X", "-H", "-q", "-t", "-p"} \
                and len(tok) > 2:
            name, value = tok[:2], tok[2:]  # attached short value: -fkey=val
        if name in ("-X", "--method"):
            if value is None:
                value, i = (args[i + 1] if i + 1 < len(args) else ""), i + 1
            method = value
        elif name in API_BODY_FLAGS:
            if value is None:
                value, i = (args[i + 1] if i + 1 < len(args) else ""), i + 1
            has_body = True
            texts.append(value)
            if name in ("-F", "--field") and "=@" in value:
                texts.append(read_file(value.split("=@", 1)[1], cwd))
        elif name == "--input":
            if value is None:
                value, i = (args[i + 1] if i + 1 < len(args) else ""), i + 1
            has_body = True
            texts.append(read_file(value, cwd))
        elif name in API_VALUE_FLAGS and value is None:
            i += 1
        i += 1
    write = has_body or (method is not None and method.upper() != "GET")
    return ("write", texts) if write else ("read", None)


def classify(args, cwd):
    """('read', None) or ('write', [texts]) for the arguments after `gh`."""
    pos = positionals(args)
    if not pos:
        return "read", None  # `gh --version`, `gh --help`
    group, verb = pos[0], pos[1] if len(pos) > 1 else None
    if group == "api":
        return classify_api(args[args.index("api") + 1:], cwd)
    if group in KNOWN_GROUPS and verb in READ_VERBS:
        return "read", None
    # A single word, an unknown group (an alias can stand for anything) and every other write
    # with no text extractor are denied; `alias set|import` land here too.
    if verb is not None and (group in TEXT_GROUPS or (group == "repo" and verb in TEXT_REPO_VERBS)):
        return "write", extract_texts(args, cwd, upload=group in UPLOAD_GROUPS)
    raise Deny(f"public-text-guard: no text extractor for `gh {group}{' ' + verb if verb else ''}`; "
               "it is denied in a public checkout. Run it yourself with `! ...` if it is meant.")


def has_glob(token):
    return any(c in token for c in "*?[")


def extract_texts(args, cwd, upload):
    """Every text a write carries. For release and gist (`upload`), bare operands after the
    group and verb are files: read as text, never a glob, a FIFO or binary."""
    texts, i, bare, prev = [], 0, 0, ""
    while i < len(args):
        tok = args[i]
        value_of_text_flag = prev in TEXT_VALUE_FLAGS
        prev = tok
        if tok == "--editor":
            raise Unresolvable("--editor")
        if tok in FILE_FLAGS:
            path = args[i + 1] if i + 1 < len(args) else ""
            if has_glob(path):
                raise Unresolvable("a glob pattern in a file argument")
            texts.append(read_file(path, cwd))
            prev = ""
            i += 2
            continue
        if tok.startswith("--") and "=" in tok:
            name, value = tok.split("=", 1)
            if name in FILE_FLAGS:
                if has_glob(value):
                    raise Unresolvable("a glob pattern in a file argument")
                texts.append(read_file(value, cwd))
            else:
                texts.append(value)
        elif tok.startswith("-F") and len(tok) > 2 and not tok.startswith("--"):
            if has_glob(tok[2:]):
                raise Unresolvable("a glob pattern in a file argument")
            texts.append(read_file(tok[2:], cwd))
        elif tok.startswith("--") or tok in ("-R",):
            pass
        elif tok.startswith("-") and tok != "-":
            if len(tok) > 2:
                texts.append(tok[2:])
        else:
            if tok == "-":
                raise Unresolvable("`-` (stdin) as a file")
            texts.append(tok)
            if not value_of_text_flag:
                bare += 1
                if bare > 2 and upload:  # past the group and verb: an operand, i.e. a file
                    if has_glob(tok):
                        raise Unresolvable("a glob pattern in a file argument")
                    if os.path.lexists(os.path.join(cwd, tok)):
                        texts.append(read_file(tok, cwd))
                elif not upload and os.path.isfile(os.path.join(cwd, tok)):
                    texts.append(read_file(tok, cwd))
        i += 1
    return texts


def privacy_check(texts, root):
    script = os.path.join(root, "scripts", "privacy-check") if root else None
    if not script or not os.path.isfile(script):
        raise Deny("public-text-guard: scripts/privacy-check was not found in the public checkout, "
                   "so the text cannot be checked.")
    try:
        r = subprocess.run([sys.executable, "-I", script, "--private", "--stdin"], cwd=root,
                           input="\n".join(texts) + "\n", capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError) as e:
        raise Deny(f"public-text-guard: privacy-check could not run ({type(e).__name__}).")
    if r.returncode != 0:
        detail = (r.stdout + r.stderr).strip()[-600:]
        raise Deny(f"public-text-guard: privacy-check refused this text for the public repo "
                   f"(exit {r.returncode}):\n{detail}")


def script_file(seg):
    """The script file a segment runs, or None."""
    words = seg.head_words
    if not words:
        return None
    cmd = os.path.basename(words[0])
    if words[0] in ("source", "."):  # sourced into the current shell: a script like any other
        args = [a for a in words[1:] if not a.startswith("-")]
        if args and ("/" in args[0] or os.path.isfile(os.path.join(seg.cwd, args[0]))):
            return args[0]
        return None
    if cmd in INTERPRETERS:
        args = words[1:]
        if any(re.match(r"^-[a-z]*c[a-z]*$", a) for a in args if a.startswith("-") and a != "--"):
            return None
        files = [a for a in args if not a.startswith("-")]
        if files and ("/" in files[0] or os.path.isfile(os.path.join(seg.cwd, files[0]))):
            return files[0]
        return None
    return words[0] if "/" in words[0] and cmd not in WRAPPERS else None


def shell_c_payload(seg):
    """The string a `bash -c` or `eval` will run, or None."""
    words = seg.head_words
    if words[:1] == ["eval"]:
        return " ".join(words[1:])
    if not words or os.path.basename(words[0]) not in SHELLS:
        return None
    for i, a in enumerate(words[1:], 1):
        if re.match(r"^-[a-z]*c[a-z]*$", a):
            return words[i + 1] if i + 1 < len(words) else ""
    return None


def reads_stdin_script(seg):
    """A shell with no script file and no -c, fed by a pipe or a `<` redirect."""
    words = seg.head_words
    if not words or os.path.basename(words[0]) not in SHELLS or shell_c_payload(seg) is not None:
        return False
    if [a for a in words[1:] if not a.startswith("-")]:
        return False  # runs a named file
    return seg.sep in ("|", "|&") or any("<" in op for op, _ in seg.redirs)


def check_bash_gh(command, cwd):
    segs, seen, final_cwd, main, cwd_unresolved = build_segments(command, cwd)
    check_config_raw(command, segs)
    check_bash_config(segs)
    gh_segs = [s for s in segs if s.is_gh]
    wrapped = [s for s in segs if s.wraps_gh]
    shellc = [s for s in segs if (shell_c_payload(s) or "") and GH_WORD.search(shell_c_payload(s))]
    scripts = [s for s in segs if script_file(s)]
    stdin_shells = [s for s in segs if reads_stdin_script(s)]
    if not (gh_segs or wrapped or shellc or scripts or stdin_shells):
        return
    if cwd_unresolved and (gh_segs or wrapped or shellc):
        # Which repo the gh call runs in is unknowable, so it cannot be judged public or not.
        raise Unresolvable("a cd, pushd or popd target with a variable, substitution, `-` or ~user "
                           "before a gh call")
    env = {}
    for s in segs:
        env.update(s.exported)
        env.update(s.env)
    all_words = [w for s in segs for w in s.words]
    # gh asks git for the repo, and GIT_DIR / GIT_WORK_TREE redirect that answer.
    git_roots = [os.path.join(final_cwd, os.path.expanduser(env[k]))
                 for k in ("GIT_DIR", "GIT_WORK_TREE") if env.get(k)]
    cwd_public = pcx.is_public(final_cwd) or any(pcx.is_public(p) for p in git_roots)
    names_public = pcx.repo_flag_names_public(all_words, env)
    if not (cwd_public or names_public):
        return
    GUARDED[0] = True

    if cwd_public:
        for s in scripts:
            check_script(s)
    if stdin_shells:
        raise Unresolvable("a shell fed a script on stdin")
    if not (gh_segs or wrapped or shellc):
        return
    if wrapped or shellc:
        raise Unresolvable("a gh call behind a wrapper, `bash -c` or `eval`" if wrapped
                           else "`bash -c` or `eval`")
    main_seg = segs[main] if main is not None else None
    if len(gh_segs) != 1 or gh_segs[0] is not main_seg or seen & set("()"):
        raise Unresolvable("a gh call behind a pipe, `;`, `&&`, `||` or in a subshell")
    seg = gh_segs[0]
    kind, texts = classify(seg.head_words[1:], seg.cwd)
    if kind == "read":
        return
    if SUBSTITUTION.search(command) or any("$" in w for w in seg.head_words) \
            or any("<" in op for op, _ in seg.redirs):
        raise Unresolvable("a command substitution, variable, heredoc or input redirection")
    root = pcx.public_root(final_cwd) if cwd_public else None
    root = root or pcx.configured_path()
    privacy_check(texts, root)


def check_script(seg):
    """In a public cwd every script a command runs is inspected, wherever it lives: a script
    outside the checkout can call gh just as well. Compiled binaries are not scripts; a missing
    file outside the checkout is the shell's problem, one inside it is denied."""
    name = script_file(seg)
    path = os.path.realpath(os.path.join(seg.cwd, name))
    roots = {os.path.realpath(r) for r in (pcx.public_root(seg.cwd), pcx.configured_path()) if r}
    inside = any(path == r or path.startswith(r + os.sep) for r in roots)
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            raise Unresolvable(f"the script {name} is not a regular file")
        with open(path, "rb") as f:
            data = f.read(MAX_FILE)
    except OSError:
        if inside:
            raise Unresolvable(f"the script {name} cannot be read")
        return
    if b"\0" in data:
        return
    if GH_WORD.search(data.decode("utf-8", errors="replace")):
        raise Unresolvable(f"the script {name} contains gh")


def check_bash(ti, cwd):
    command = ti.get("command")
    if not isinstance(command, str) or not command.strip():
        return
    check_bash_plumbing(command, cwd)
    try:
        check_bash_gh(command, cwd)
    except ValueError:  # shlex could not parse it
        if "ai-workflow" in command.casefold() or names_config(command, config_renderings()):
            raise Deny(config_denial("a path in this command"))
        # Wherever it runs: an unparseable command's `cd` cannot be followed, so the cwd is unknown.
        if "lefthook-local" in command.casefold():
            raise Deny(lefthook_local_denial())
        if GH_WORD.search(command) and (pcx.is_public(cwd)
                                        or pcx.repo_flag_names_public(command.split(), {})):
            raise Unresolvable("a command line that cannot be parsed")


def main():
    try:
        data = json.load(sys.stdin)
        tool = data.get("tool_name")
        cwd = data.get("cwd") or os.getcwd()
        ti = data.get("tool_input") or {}
        is_mcp = isinstance(tool, str) and tool.startswith("mcp__")
        if not isinstance(ti, dict) and not is_mcp:
            return
    except Exception:
        return
    if pcx is None or sw is None:
        emit_deny("public-text-guard: a guard helper could not load, so this call is denied. Ask the "
                  "human to restore the hooks directory (`! ...`).")
    try:
        if tool in ("Write", "Edit", "NotebookEdit", "MultiEdit"):
            check_edit(ti, cwd)
        elif tool == "Bash":
            check_bash(ti, cwd)
        elif is_mcp:
            check_mcp(ti, cwd)
    except Deny as e:
        emit_deny(str(e))
    except Exception as e:
        # Fail closed only where a guard applied; an error before that point means no decision.
        if GUARDED[0]:
            emit_deny(f"public-text-guard: internal error ({type(e).__name__}); denied.")


if __name__ == "__main__":
    main()
