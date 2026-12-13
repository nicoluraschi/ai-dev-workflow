"""Shared by the PreToolUse guards (gate-state-guard.py, public-text-guard.py): a small shell
tokenizer and segment model, and what the guards ask of it.

A speed bump against drift, not a parser of bash. Moved here from public-text-guard.py without a
change of behavior: comment stripping that follows bash (`#` only at a word start), `shlex`
segments split on `;&|()`, env prefixes, redirects, wrappers, a `cd` that moves the cwd of the
segments after it. Stdlib only. Every importer wraps the import: a guard that cannot load this
module denies.
"""
import fnmatch
import glob
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.parse

import public_checkout as pcx

MAX_PATH = 1024   # macOS PATH_MAX: the OS refuses a longer path, so there is nothing to judge
FILE_URL = re.compile(r"file:(//)?", re.I)
URL_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
FILE_NOISE = re.compile(r"[\t\r\n]")
LEADING_NOISE = "".join(chr(i) for i in range(33))   # blanks and control characters
SEPARATORS = set(";&|()")
WRAPPERS = {"env", "command", "exec", "time", "nohup", "nice", "builtin"}
# Heads that never run their words as a command. Not `brew` (`brew ruby -e`, `brew sh`); `man` only
# without a pager or HTML-viewer option (non_exec), since `man -P '<cmd>' x` runs <cmd> (5s round 9).
NON_EXEC_HEADS = {"which", "type", "echo", "printf", "grep", "rg", "man", "ls", "cat",
                  "head", "tail", "command"}
MAN_EXEC_OPTION = re.compile(r"^-(?:[A-Za-z]*[PH]|-pager|-html)")


def non_exec(seg):
    """The segment's head never runs its words as a command (NON_EXEC_HEADS; `man` without -P/-H and
    without a MANPAGER or PAGER in its env)."""
    if seg.head == "man":
        return not any(MAN_EXEC_OPTION.match(w) for w in seg.head_words[1:]) \
            and not {"MANPAGER", "PAGER"} & set(seg_env(seg))
    return seg.head in NON_EXEC_HEADS
READ_HEADS = {"cat", "head", "tail", "grep", "rg", "ls", "jq", "stat", "diff", "wc", "file", "find",
              "sort", "uniq"}
CD_COMMANDS = pcx.CD_COMMANDS


def normalize(text):
    """Casefold, drop quotes and backslashes, collapse `//` and `/./`, as gate-state-guard does."""
    t = str(text or "").casefold().replace('"', "").replace("'", "").replace("\\", "")
    while "/./" in t or "//" in t:
        t = t.replace("/./", "/").replace("//", "/")
    return t


def strip_comments(command):
    """Drop shell comments the way bash does: an unquoted `#` that starts a word runs to the end of
    the line. shlex instead ends a word at any `#`, so `echo x#; rm f` would hide the `rm`."""
    out, quote, esc, word_start, skipping = [], None, False, True, False
    for ch in command:
        if skipping:
            if ch == "\n":
                skipping, word_start = False, True
                out.append(ch)
            continue
        if esc:
            esc, word_start = False, False
        elif quote:
            if ch == "\\" and quote == '"':
                esc = True
            elif ch == quote:
                quote = None
            word_start = False
        elif ch == "\\":
            esc, word_start = True, False
        elif ch in "'\"":
            quote, word_start = ch, False
        elif ch == "#" and word_start:
            skipping = True
            continue
        else:
            word_start = ch.isspace() or ch in ";&|()<>"
        out.append(ch)
    return "".join(out)


def parse(command):
    """([(tokens, separator before)], set of separators seen)."""
    lexer = shlex.shlex(pcx.newlines_to_semicolons(strip_comments(command)), posix=True,
                        punctuation_chars=True)
    lexer.commenters = ""  # strip_comments already dropped the real ones
    lexer.whitespace_split = True
    segs, cur, sep, seen = [], [], None, set()
    for tok in lexer:
        if tok and set(tok) <= SEPARATORS:   # an empty quoted word (`""`) is a word, not a separator
            if cur:
                segs.append((cur, sep))
                cur = []
            sep = tok
            seen.add(tok)
        else:
            cur.append(tok)
    if cur:
        segs.append((cur, sep))
    return segs, seen


def split_env(tokens):
    env = {}
    while tokens and re.match(r"^[A-Za-z_]\w*=", tokens[0]):
        k, v = tokens[0].split("=", 1)
        env[k] = v
        tokens = tokens[1:]
    return env, tokens


def split_redirects(tokens):
    """(words, [(operator, target)])."""
    words, redirs, i = [], [], 0
    while i < len(tokens):
        tok = tokens[i]
        if ("<" in tok or ">" in tok) and set(tok) <= set("<>&|"):
            if words and words[-1].isdigit():
                words.pop()  # the fd in `2>file`
            target = tokens[i + 1] if i + 1 < len(tokens) else ""
            redirs.append((tok, target))
            i += 2
        else:
            words.append(tok)
            i += 1
    return words, redirs


def strip_wrappers(words):
    while words and os.path.basename(words[0]) in WRAPPERS:
        words = split_env(words[1:])[1]
        while words and words[0].startswith("-") and len(words[0]) > 1 and words[0] not in ("-v", "-V"):
            words = words[1:]
    return words


class Seg:
    def __init__(self, tokens, sep, cwd):
        self.env, rest = split_env(tokens)
        self.words, self.redirs = split_redirects(rest)
        self.sep = sep
        self.cwd = cwd
        self.head_words = strip_wrappers(self.words)
        self.head = os.path.basename(self.head_words[0]) if self.head_words else ""

    @property
    def is_gh(self):
        return self.head == "gh"

    @property
    def wraps_gh(self):
        if self.is_gh or non_exec(self) or self.head == "":
            return False
        if self.head == "-v" or self.head_words[:1] == ["-v"]:
            return False
        if self.head == "man":
            return True   # a pager option or env: `man -P '<cmd>'` runs <cmd> (5s rounds 9-10)
        # Inside a word too: `brew ruby -e 'system("gh ...")'` (5s round 9).
        return any(os.path.basename(p) == "gh" for w in self.head_words[1:]
                   for p in re.split(r"[\s'\"=();&|`]+", w) if p)


def build_segments(command, cwd):
    """(segments, separators seen, final cwd of the prefix, index of the main segment, whether a
    cd/pushd/popd target could not be resolved)."""
    pieces, seen = parse(command)
    segs, main, exported = [], None, {}
    unresolved = pcx.cd_untrusted([t for t, _ in pieces],
                                  [Seg(t, s, cwd).head for t, s in pieces], seen)
    for tokens, sep in pieces:
        seg = Seg(tokens, sep, cwd)
        if seg.head in CD_COMMANDS:
            target = pcx.cd_target(seg.head, seg.head_words[1:])
            if target is None or "CDPATH" in seg.env or "CDPATH" in exported:
                unresolved = True  # CDPATH can send a relative `cd` anywhere
            else:
                cwd = os.path.join(cwd, os.path.expanduser(target))
        elif seg.head == "export":
            exported.update(split_env(seg.words[1:])[0])
        seg.exported = dict(exported)
        segs.append(seg)
        if main is None and seg.head_words and seg.head not in CD_COMMANDS + ("export",):
            main = len(segs) - 1
            seg.cwd = cwd
    return segs, seen, cwd, main, unresolved


def under(path, root):
    """True when `path` is `root` or inside it. Textual check on casefolded strings (covers a
    target that does not exist yet and case variants), then an (st_ino, st_dev) walk up the path
    (covers symlinked ancestors). Same technique as block-edits-on-main.py, repeated here."""
    try:
        if os.path.commonpath([path.casefold(), root.casefold()]) == root.casefold():
            return True
    except ValueError:
        pass
    try:
        rs = os.stat(root)
        root_id = (rs.st_ino, rs.st_dev)
    except OSError:
        return False
    d = path
    while True:
        try:
            st = os.stat(d)
            if (st.st_ino, st.st_dev) == root_id:
                return True
        except OSError:
            pass
        parent = os.path.dirname(d)
        if parent == d:
            return False
        d = parent


# --- MCP paths -----------------------------------------------------------------------------------

def walk_strings(value):
    """Yield (string, under_path_key) for every string in a JSON value, iteratively (a deeply
    nested input cannot exhaust the stack). A key whose name contains `path` or `file`, any case,
    marks everything below it."""
    stack = [(value, False)]
    while stack:
        v, keyed = stack.pop()
        if isinstance(v, str):
            yield v, keyed
        elif isinstance(v, dict):
            stack.extend((x, keyed or any(w in str(k).casefold() for w in ("path", "file")))
                         for k, x in v.items())
        elif isinstance(v, (list, tuple)):
            stack.extend((x, keyed) for x in v)


def is_url(s, bases=()):
    """A leading `scheme://` that normalization leaves in place. `a://../x` is not one: the `..`
    cancels the `a:` segment, as Node's path.resolve does, and it lands on a local path. Nor is it
    one when an entry named like the scheme (`a:`, a symlink Bash planted) exists under a base the
    string is resolved against: it is then a local path."""
    m = URL_SCHEME.match(s)
    if not m:
        return False
    scheme = m.group(0).split("/")[0]
    if any(os.path.lexists(os.path.join(b, scheme)) for b in bases):
        return False
    return os.path.normpath(s).startswith(scheme)


def mcp_paths(ti, bases=()):
    """The strings of an MCP tool input that may name a local path: every string under a key
    containing `path` or `file`; elsewhere a string with `/`; a file URL anywhere, decoded to its
    path. A real `scheme://` URL (not `file`) is skipped; `bases` are the directories a relative
    string is resolved against."""
    out = []
    for s, keyed in walk_strings(ti):
        # As Node's fileURLToPath reads it: no tab/CR/LF, no leading blanks or control characters,
        # backslashes as slashes.
        c = FILE_NOISE.sub("", s).lstrip(LEADING_NOISE).replace("\\", "/")
        url = FILE_URL.match(c)
        if url:
            rest = urllib.parse.unquote(c[url.end():])
            if url.group(1):   # file://host/path: drop the host
                rest = rest if rest.startswith("/") else rest[rest.find("/"):] if "/" in rest else ""
            else:              # file:/abs and file:abs both read as absolute
                rest = rest if rest.startswith("/") or not rest else "/" + rest
            s = rest
        elif is_url(s, bases) or not (keyed or "/" in s):
            continue   # a real URL is never a local path; any other string needs a key or a `/`
        if s:
            out.append(s)
    return out


def mcp_forms(ti, cwd, project_dir=None):
    """(requested, resolved) for each path string of an MCP input, a relative one against the
    payload cwd and the project dir: requested is expanded and normalized, resolved goes through
    symlinks. A guard judges both; either one in a target denies."""
    bases = [os.path.abspath(cwd if isinstance(cwd, str) and cwd else os.getcwd())]
    if project_dir:
        bases.append(os.path.abspath(project_dir))
    bases = list(dict.fromkeys(bases))
    for p in mcp_paths(ti, bases):
        p = os.path.expanduser(p.split("\x00", 1)[0])   # the OS never sees past a NUL (realpath raises)
        if not p:
            continue
        for full in ([p] if os.path.isabs(p) else [os.path.join(b, p) for b in bases]):
            requested = os.path.normpath(full)
            if len(requested) > MAX_PATH:
                continue   # before any realpath/stat work
            yield requested, os.path.realpath(full)


def bare_cd(seg):
    return not seg.env and bool(seg.words) and seg.words[0] in CD_COMMANDS


# --- what a command writes -----------------------------------------------------------------------

PLAIN_WRITERS = {"rm", "tee", "touch", "unlink", "chmod", "chflags"}
MODE_FIRST = {"chmod", "chflags"}   # their first operand is a mode or a flag set, not a path


def expand(token, cwd):
    """`token` as an absolute path (`~`, `$HOME`, `${HOME}` and a relative token against `cwd`), or
    None when a variable or substitution is left. Glob characters stay as written."""
    home = os.path.expanduser("~")
    token = token.replace("${HOME}", home).replace("$HOME", home)
    if "$" in token or "`" in token:
        return None
    return os.path.join(cwd, os.path.expanduser(token))


def redirect_writes(op, target):
    """An output redirect to a file: `>` in the operator, a target, and not an fd duplication
    (`2>&1`, `>&2`, `>&-`). `&>` and `&>>` always write: `&>2` is a file named `2`."""
    if op.startswith("&>"):
        return bool(target)
    return ">" in op and bool(target) and not ("&" in op and (target.isdigit() or target == "-"))


def operands(args):
    """The words of `args` that are not options (everything after `--` counts)."""
    out = []
    for i, a in enumerate(args):
        if a == "--":
            out.extend(args[i + 1:])
            break
        if not (a.startswith("-") and len(a) > 1):
            out.append(a)
    return out


def copy_operands(args):
    """(operands, target directory or None) of a cp, mv or ln: `-t <dir>`, `-tdir`-style clusters
    ending in t, `--target-directory[=]<dir>`; options are dropped, everything after `--` counts."""
    ops, target_dir, i = [], None, 0
    while i < len(args):
        a = args[i]
        if a == "--":
            ops.extend(args[i + 1:])
            break
        if a.startswith("--target-directory="):
            target_dir = a.split("=", 1)[1]
        elif a == "--target-directory" or (a.startswith("-") and not a.startswith("--") and a.endswith("t")):
            target_dir = args[i + 1] if i + 1 < len(args) else None
            i += 1
        elif not (a.startswith("-") and len(a) > 1):
            ops.append(a)
        i += 1
    return ops, target_dir


def copy_destination(head, args):
    """The one path a `cp` or `ln` writes: `-t <dir>`, else the last of two or more operands, else
    (a single `ln` operand) its basename in the cwd, returned as `./<basename>`."""
    ops, target_dir = copy_operands(args)
    if target_dir is not None:
        return [target_dir]
    if len(ops) >= 2:
        return [ops[-1]]
    if head == "ln" and ops:
        return ["./" + os.path.basename(ops[0].rstrip("/"))]
    return []


def write_targets(command, cwd):
    """The paths `command` writes, absolute, in order: `>`/`>>` targets (not an fd dup like
    `2>&1`); every operand of rm, tee, touch, unlink, chmod, chflags (chmod and chflags minus their
    mode); mv's sources and destination; cp's and ln's destination only. A `cd` moves `cwd` for the
    segments after it. Operands with a variable are skipped, globs stay as written. Never raises:
    a command shlex cannot tokenize has no targets here (`names` searches its raw text)."""
    try:
        segs = build_segments(command, cwd)[0]
        out = []
        for seg in segs:
            raw = [t for op, t in seg.redirs if redirect_writes(op, t)]
            args = seg.head_words[1:]
            if seg.head in PLAIN_WRITERS | {"mv"}:
                ops = operands(args)
                raw += ops[1:] if seg.head in MODE_FIRST else ops
            elif seg.head in ("cp", "ln"):
                raw += copy_destination(seg.head, args)
            for tok in raw:
                full = expand(tok, seg.cwd)
                if full:
                    out.append(os.path.normpath(full) if tok.startswith("./") else full)
        return out
    except Exception:
        return []


# --- the spec §3 Bash rule -----------------------------------------------------------------------

GLOB_CHARS = set("*?[")
# Forms whose effect the segment model cannot see: command and process substitutions, ANSI-C quotes
# (they also defeat comment stripping), escaped whitespace. Any of them in a command that names a
# protected path denies it, and the raw text is searched unstripped.
UNSAFE = re.compile(r"\$\(|`|<\(|>\(|\$'|\\\s")
# A quoted or escaped separator or redirect (`";"`, `'|'`, `\;`, `"<"`) comes back from shlex as a
# bare operator token, so parse() would split one command in two (`sort a ";" ls -o b`) or read the
# next word as a redirect target (`sort "<" -o b`), while bash runs one sort that writes b. Denied
# when the command names a protected path.
QUOTED_SEP = re.compile(r"""(["'])[;&|()<>\n]+\1|\\[;&|()<>]""")


def components(path):
    return [c for c in path.casefold().split(os.sep) if c]


class Protected:
    """One class of paths a guard protects (`label` is what a deny message calls it).

    roots   a path equal to or under one hits (checked on the literal and the resolved path)
    tails   a path ending in these components hits, any case: ((".claude", "settings.local.json"),)
    names   text that names the class where a path cannot be worked out (an operand with a variable,
            a quoted or substituted string): searched, normalized, in the operands and the raw text
    ancestors    a Bash operand equal to one of these paths hits; so does a parent of one, but only
                 where the segment acts on it (rm, rmdir, unlink, chmod, chflags operands, mv
                 sources: `rm -rf ~` for `~/.claude`); a path under one does not, and `hits` does not
                 use them
    whole_names  text that names an ancestor as a whole path only: followed by the end, a blank, a
                 quote, a glob character, a shell separator, or a closing `/` and then one of those
    skill_roots  a `python3` script under one of these is a plain read for this class (a command
                 that names another class too is exempt only if every class it names says so)
    skill_args_ok  what such a script is given may name this class (the transcripts: AC 18 reads);
                 any other protected path among its arguments denies
    prefixes     ((dir, stem, deep),): a path under `dir` whose first component there (`deep`: any
                 component) starts with `stem`, any case, hits (`config*`, `lefthook*`); textual, so
                 pass `dir` both literal and resolved
    prefix_names text that names the class as a prefix (no word boundary after it)
    """

    def __init__(self, label, roots=(), tails=(), names=(), ancestors=(), whole_names=(), skill_roots=(),
                 skill_args_ok=False, prefixes=(), prefix_names=()):
        self.label = label
        self.skill_args_ok = skill_args_ok
        self.prefixes = tuple((d.rstrip(os.sep).casefold(), s.casefold(), deep) for d, s, deep in prefixes)
        self.prefix_names = tuple(normalize(n) for n in prefix_names)
        self.roots = tuple(roots)
        self.tails = tuple(tuple(c.casefold() for c in t) for t in tails)
        self.names = tuple(normalize(n) for n in names)
        self.ancestors = tuple(ancestors)
        self.whole_names = tuple(normalize(n) for n in whole_names)
        self.skill_roots = tuple(skill_roots)
        # The last component of each root and tail: what a path component must equal for a word with
        # an unexpandable `${...}` to name the class.
        self.component_names = {components(r)[-1] for r in self.roots if components(r)} \
            | {t[-1] for t in self.tails}

    def hits(self, path):
        """`path`, absolute and without glob characters, is in the class."""
        if any(under(path, r) for r in self.roots):
            return True
        parts = components(path)
        if any(parts[-len(t):] == list(t) for t in self.tails):
            return True
        p = path.casefold()
        for d, stem, deep in self.prefixes:
            if p.startswith(d + os.sep):
                below = components(p[len(d):])
                if any(c.startswith(stem) for c in (below if deep else below[:1])):
                    return True
        return False

    def covers(self, pattern):
        """`pattern`, absolute with glob characters, can match a path of the class: it matches a
        root or something under one, or its last components match a tail's (with at least one
        literal component among them, so `/a/*/*` is not a hit). Matched as text, no filesystem
        walk; the part of the pattern before its first glob is also tried resolved."""
        parts = components(pattern)
        literal = []
        for c in pattern.split(os.sep):
            if GLOB_CHARS & set(c):
                break
            literal.append(c)
        resolved = components(os.path.realpath(os.sep.join(literal) or os.sep)) \
            + parts[len([c for c in literal if c]):]
        for forms in (parts, resolved):
            for r in self.roots:
                rc = components(r)
                if len(forms) >= len(rc) and all(fnmatch.fnmatchcase(a, b) for a, b in zip(rc, forms)):
                    return True
            for t in self.tails:
                k = min(len(t), len(forms))
                tail, tip = t[-k:], forms[-k:]
                if all(fnmatch.fnmatchcase(a, b) for a, b in zip(tail, tip)) \
                        and any(not GLOB_CHARS & set(b) for b in tip):
                    return True
        return False

    def ancestor_hits(self, path):
        """`path`, absolute and without glob characters, is one of the ancestors or a parent of one."""
        return any(under(a, path) for a in self.ancestors)

    def ancestor_is(self, path):
        """`path` is one of the ancestors themselves (same path, any case or symlink)."""
        return any(under(a, path) and under(path, a) for a in self.ancestors)

    def named_in(self, text):
        """The class's text names appear in `text` (normalized here), on a word boundary; the whole
        names only as a whole path (`~/.claude` and `~/.claude/*`, not `~/.claude/plans`)."""
        t = normalize(text)
        return any(n in t for n in self.prefix_names) \
            or any(re.search(re.escape(n) + r"(?![\w.-])", t) for n in self.names) \
            or any(re.search(re.escape(n) + r"(?:/(?:\.{1,2}|" + re.escape(n.rsplit("/", 1)[-1]) + r"))*/?"
                             r"(?![\w.\-/])", t) for n in self.whole_names)


BRACE_GROUP = re.compile(r"\{[^{}]*\}")


def with_brace_stars(word):
    """The word, and (when it holds `{a,b}` groups, nested ones included) the word with every group
    replaced by `*`: a glob that matches whatever the groups would expand to. Brace expansion is not
    followed, only over-approximated, as public-text-guard does for the config dir."""
    star = word
    while BRACE_GROUP.search(star):
        star = BRACE_GROUP.sub("*", star)
    return [word] if star == word else [word, star]


_iglob = glob.iglob
GLOB_BUDGET = 2.0      # seconds for all the globs of one `names` call; a hook has 10 s
GLOB_CAP = 10000       # matches per glob
_glob_deadline = []
_glob_cache = {}


def glob_matches(pattern):
    """What `pattern` matches on disk, or None when the walk outruns the budget or the cap or fails:
    a timed-out hook would let the command run, so the caller reads None as a hit."""
    if pattern in _glob_cache:
        return _glob_cache[pattern]
    if not _glob_deadline:
        _glob_deadline.append(time.monotonic() + GLOB_BUDGET)
    found = []

    def walk():
        try:
            for i, m in enumerate(_iglob(pattern)):
                if i >= GLOB_CAP:
                    found.append(None)
                    return
                found.append(m)
        except Exception:
            found.append(None)
    t = threading.Thread(target=walk, daemon=True)
    t.start()
    t.join(max(0.0, _glob_deadline[0] - time.monotonic()))
    _glob_cache[pattern] = None if t.is_alive() or None in found else found
    return _glob_cache[pattern]


def dir_children(seg):
    """The paths a cp, mv or ln writes when its destination is a directory (a trailing slash, `-t`,
    or one that exists; a glob stands for each directory it matches): destination/basename(source)
    for each source. None when a glob destination outruns its budget."""
    if seg.head not in ("cp", "mv", "ln"):
        return []
    ops, target_dir = copy_operands(seg.head_words[1:])
    if target_dir is not None:
        dest, sources = target_dir, ops
    elif len(ops) >= 2:
        dest, sources = ops[-1], ops[:-1]
    else:
        return []
    dirs = []
    for word in with_brace_stars(dest):   # `{a,b}` groups in the destination are starred first
        full = expand(word, seg.cwd)
        if not full or "\x00" in full:
            continue
        hint = target_dir is not None or word.endswith("/")
        if GLOB_CHARS & set(full):   # a glob destination: every directory it matches
            matches = glob_matches(full)
            if matches is None:
                return None
            dirs += [m for m in matches if hint or os.path.isdir(m)]
        elif hint or os.path.isdir(full):
            dirs.append(full)
    # A source's basename may itself be a glob or hold a brace group: the child is then a pattern.
    bases = [b for s in sources for b in with_brace_stars(os.path.basename(s.rstrip("/")))
             if b and "$" not in b and "\x00" not in b]
    return [os.path.join(d, b) for d in dirs for b in bases]


def seg_names(seg, cls):
    """Does this segment name the class: by a path its words or redirect targets work out to (a glob
    is expanded on disk and each match judged; so is `dest/basename` of a cp, mv or ln into a
    directory), or by text (an env value, an operand with a variable, a name inside another word)."""
    items = list(seg.words) + [t for _, t in seg.redirs]
    if any(cls.named_in(w) for w in items + [f"{k}={v}" for k, v in seg.env.items()]):
        return True
    # A `${VAR:-x}` word cannot be expanded, but a protected name among its components names the class.
    if any("${" in w and cls.component_names & set(components(w)) for w in items):
        return True
    paths = []   # (path, whether the segment acts on it)
    acted = acted_words(seg)
    for item in items:
        for word in with_brace_stars(item):
            full = expand(word, seg.cwd)
            if not full or "\x00" in full:
                continue
            if GLOB_CHARS & set(full):
                matches = glob_matches(full)
                if matches is None or cls.covers(os.path.normpath(full)):
                    return True
                paths += [(m, item in acted) for m in matches]
            else:
                paths.append((full, item in acted))
    children = dir_children(seg)
    if children is None:
        return True
    for full, acts in paths + [(c, False) for c in children]:
        if GLOB_CHARS & set(full):   # a child built from a globbed source name: match the pattern
            if cls.covers(os.path.normpath(full)):
                return True
        elif len(full) <= MAX_PATH:
            forms = (os.path.normpath(full), os.path.realpath(full))
            if any(cls.hits(f) for f in forms):
                return True
            # A `cd` writes nothing (`cd ~ && git status` does not name `~/.claude`), and a parent of
            # an ancestor is named only by a segment that acts on it: `rm -rf ~`, not `cp x ~`.
            if seg.head not in CD_COMMANDS and any(
                    cls.ancestor_is(f) or (acts and cls.ancestor_hits(f)) for f in forms):
                return True
    return False


ACTING = {"rm", "rmdir", "unlink", "chmod", "chflags"}


def acted_words(seg):
    """The words of `seg` whose path the command removes, moves away or changes in place: every
    operand of rm, rmdir, unlink, chmod, chflags, mv's sources, and the start paths of a `find`
    with -delete, -exec* or -ok*."""
    args = seg.head_words[1:]
    if seg.head in ACTING:
        return set(operands(args))
    if seg.head == "mv":
        ops, target_dir = copy_operands(args)
        return set(ops if target_dir is not None else ops[:-1])
    if seg.head == "find" and any(a.startswith(("-exec", "-ok")) or a == "-delete" for a in args):
        start = []   # the start paths: the words before the first expression
        for a in args:
            if a in ("-H", "-L", "-P"):
                continue
            if a.startswith("-") or a == "!":
                break
            start.append(a)
        return set(start)
    return set()


def named(command, cwd, protected):
    """[(Protected, segment)] for each class of `protected` the command names, one entry per naming
    segment; (class, None) for a class named in the raw text only (inside quotes, `-c` strings,
    substitutions: unstripped when UNSAFE forms are present, comments dropped otherwise), and for
    every class whose text names appear in a command shlex cannot tokenize."""
    _glob_deadline.clear()
    _glob_cache.clear()
    try:
        segs = build_segments(command, cwd)[0]
    except ValueError:
        return [(p, None) for p in protected if p.named_in(command)]
    text = command if UNSAFE.search(command) else strip_comments(command)
    out = []
    for p in protected:
        found = [(p, s) for s in segs if seg_names(s, p)]
        if not found and p.named_in(text):
            found = [(p, None)]
        out.extend(found)
    return out


def names(command, cwd, protected):
    """`named` with each class as its label."""
    return [(p.label, seg) for p, seg in named(command, cwd, protected)]


WRITE_HEADS = PLAIN_WRITERS | {"mv", "cp", "ln", "install", "rsync", "tar", "sed", "perl", "dd", "truncate"}


def writes_after_lost_cd(command, cwd):
    """A write segment (a writer head or an output redirect) follows a `cd` whose target cannot be
    worked out: a variable or substitution, a glob, `-`, `~user`, or CDPATH. Where the write lands is
    unknowable, so `rule` denies it (owner's partial fix for relative operands after such a cd)."""
    try:
        segs = build_segments(command, cwd)[0]
    except ValueError:
        return False   # `names` searches the raw text of a command shlex cannot tokenize
    lost = cdpath = False
    for seg in segs:
        # CDPATH assigned or exported anywhere before: every later cd may go anywhere.
        cdpath = cdpath or "CDPATH" in seg.env or any(w.startswith("CDPATH=") for w in seg.words)
        if seg.head in CD_COMMANDS:
            target = pcx.cd_target(seg.head, seg.head_words[1:])
            lost = lost or cdpath or target is None or bool(GLOB_CHARS & set(target))
        elif lost and (seg.head in WRITE_HEADS
                       or any(redirect_writes(op, t) and t != "/dev/null" for op, t in seg.redirs)):
            return True
    return False


def rule(command, cwd, protected):
    """The spec §3 Bash rule. The label of the first class `command` names unless every segment is
    a plain read (a read head with no wrapper, path or env prefix, no output redirect, no exec
    option), a bare `cd`, or (when every class named has `skill_roots`) a `python3` skill script
    (`skill_read`), and the command holds no UNSAFE form; None otherwise. Every segment
    counts, not only the naming ones: an earlier `export PATH=...` or a later `| xargs rm` changes
    what the read does. Never raises: an error denies with the first class."""
    try:
        if protected and writes_after_lost_cd(command, cwd):
            return protected[0].label
        hits = named(command, cwd, protected)
        if not hits:
            return None
        label = hits[0][0].label
        if any(seg is None for _, seg in hits) or UNSAFE.search(command) or QUOTED_SEP.search(command):
            return label
        segs = build_segments(command, cwd)[0]
        # A skill script runs as a read only when every class the command names says so.
        skill_roots = [r for p, _ in hits for r in p.skill_roots] if all(p.skill_roots for p, _ in hits) else []
        strict = [p for p in protected if not p.skill_args_ok]
        return None if all(plain_read(s) or bare_cd(s) or skill_read(s, skill_roots, strict)
                           for s in segs) else label
    except Exception:
        return protected[0].label if protected else None


def skill_read(seg, roots, strict=()):
    """`python3 <script>` where the head word is exactly `python3` (no env prefix or wrapper, no
    output redirect) and the first operand, with no `-c` or `-m` option before it and no `..`
    component, is a script under one of `roots` once expanded and normalized. Nothing the script is
    given (words after it, redirect targets) may name a class of `strict`."""
    if not roots or seg.env or not seg.words or seg.words[0] != "python3" \
            or any(">" in op for op, _ in seg.redirs):
        return False
    for i, arg in enumerate(seg.words[1:], 1):
        if arg.startswith("-") and len(arg) > 1:
            if not arg.startswith("--") and ("c" in arg or "m" in arg):
                return False
            continue
        full = expand(arg, seg.cwd)
        if not full or ".." in arg.split("/") or GLOB_CHARS & set(arg) \
                or not any(os.path.normpath(full).startswith(r.rstrip(os.sep) + os.sep) for r in roots):
            return False
        given = Seg(["true"], seg.sep, seg.cwd)   # a segment holding only what the script is given
        given.words, given.redirs = seg.words[i + 1:], seg.redirs
        return not any(seg_names(given, cls) for cls in strict)
    return False


def sort_writes(arg):
    """A `sort` option that writes a file, runs a program or puts temporary files in a directory: a
    short cluster holding `o` or `T`, or any long option that abbreviates `--output`,
    `--compress-program` or `--temporary-directory` (getopt_long takes a unique prefix, so `--out=`
    and `--c=` count)."""
    if arg.startswith("--") and len(arg) > 2:
        name = arg[2:].split("=", 1)[0]
        return any(full.startswith(name) for full in ("output", "compress-program", "temporary-directory"))
    return arg.startswith("-") and not arg.startswith("--") and ("o" in arg or "T" in arg)


def uniq_writes(args):
    """`uniq` given a word after its input file: BSD uniq stops reading options at the first file
    name, so whatever follows it (`-y`, `-/../x`) is the output file. Words after `--` count alike.
    An option's value (`-f 1 x`) reads as a file name here: a false deny, never a missed write."""
    for i, a in enumerate(args):
        if a == "--":
            return len(args) - i - 1 > 1
        if not (a.startswith("-") and len(a) > 1):
            return i < len(args) - 1
    return False


def plain_read(seg):
    """A bare read command: no wrapper, path, or env prefix in front, no output redirect to a file
    (an fd duplication like `2>&1` and `/dev/null` write nothing), no option that runs another
    program or names an output file (`sort -o`, uniq's second operand)."""
    first = seg.words[0] if seg.words else ""
    if seg.env or first not in READ_HEADS \
            or any(redirect_writes(op, t) and t != "/dev/null" for op, t in seg.redirs):
        return False
    args = seg.head_words[1:]
    if seg.head == "sort" and any(sort_writes(a) for a in args):
        return False
    if seg.head == "uniq" and uniq_writes(args):
        return False
    if seg.head == "rg" and any(a.startswith("--pre") for a in args):
        return False
    if seg.head == "find" and any(a.startswith(("-exec", "-ok", "-fprint")) or a in ("-delete", "-fls")
                                  for a in args):
        return False
    return True


# --- git config writes ---------------------------------------------------------------------------

SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
GIT_VALUE_OPTIONS = {"-c", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
UNKNOWN = ""          # a path a variable or substitution hides
OPAQUE = "unknown"    # the scope of a `git config` the parser cannot follow (a runner, an alias)
# As suite-form-guard reads them: a read needs a read flag, and every other flag must be passive.
CONFIG_READ_FLAGS = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color",
                     "--get-colorbool", "--list", "-l"}
CONFIG_PASSIVE_FLAGS = {"--local", "--global", "--system", "--worktree", "--show-origin",
                        "--show-scope", "--name-only", "-z", "--null", "--includes", "--no-includes",
                        "--file", "-f", "--blob"}
CONFIG_VALUE_FLAGS = {"--file", "-f", "--blob"}


def shell_payload(words):
    """The string a `bash -c` (any shell, `-c` in a flag cluster) or an `eval` will run, or None."""
    if not words:
        return None
    if os.path.basename(words[0]) == "eval":
        return " ".join(words[1:])
    if os.path.basename(words[0]) not in SHELLS:
        return None
    for i, a in enumerate(words[1:], 1):
        if re.match(r"^-[a-z]*c[a-z]*$", a):
            return words[i + 1] if i + 1 < len(words) else None
    return None


def long_option(arg, name, shortest):
    """`arg` (before any `=`) is `name` or a prefix of it at least `shortest` characters long: git's
    parse-options takes any unique prefix (`--gl` is `--global`)."""
    word = arg.split("=", 1)[0]
    return word.startswith("--") and len(word) >= shortest and name.startswith(word)


class GitConfigWrite:
    """One `git config` call that is not a read. scope: "global", "system", OPAQUE or None; file:
    the `--file` path (UNKNOWN when it holds a variable) or None; repos: the directories git reads
    the repo config from (`-C`, `--git-dir`, GIT_DIR, GIT_COMMON_DIR, the cwd), UNKNOWN for one a
    variable hides."""

    def __init__(self, scope, file, repos):
        self.scope, self.file, self.repos = scope, file, repos


def config_is_read(args):
    """The arguments after `config` only read: `get`/`list`, or a read flag and only passive ones."""
    if args[:1] in (["get"], ["list"]):
        return True
    flags, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a.startswith("-"):
            flags.append(a.split("=", 1)[0])
            skip = a in CONFIG_VALUE_FLAGS
    return any(f in CONFIG_READ_FLAGS for f in flags) \
        and all(f in CONFIG_READ_FLAGS | CONFIG_PASSIVE_FLAGS for f in flags)


def git_word(word):
    """`word`, a lowercased basename, is `git` or a glob with at least two literal characters that
    matches it (`gi?`, `gi[t]`; not `*` or `???`, which would make `rm *` a git call)."""
    if word == "git":
        return True
    literal = re.sub(r"[*?]", "", re.sub(r"\[[^\]]*\]", "x", word))   # a bracket is one character
    return bool(GLOB_CHARS & set(word)) and len(literal) >= 2 and fnmatch.fnmatchcase("git", word)


def opaque_git_config(seg):
    """A segment that may run `git config` where the parser cannot follow it: git run by something
    that is not a wrapper (`timeout`, `xargs`, `find -exec`, `sudo`), a `git-config` word, or a `-c
    alias.*` whose value holds `config`. Deny by default, as suite-form-guard does."""
    words = seg.head_words
    if seg.head.lower() == "git":
        values = [words[i + 1] for i, a in enumerate(words[:-1]) if a in ("-c", "--config-env")]
        return any(v.casefold().startswith("alias.") and ("config" in v.casefold() or "=!" in v)
                   for v in values) or alias_reaches_config(seg)
    if non_exec(seg):
        return False
    if seg.head == "man":
        return True   # a pager option or env runs a command the parser cannot see (5s rounds 9-10)
    parts = [os.path.basename(w).lower() for tok in words for w in re.split(r"[\s=;&|()!'\"`]+", tok) if w]
    if "git-config" in parts or any(git_word(p) and "config" in parts[i + 1:] for i, p in enumerate(parts)):
        return True
    if seg.head in CD_COMMANDS:
        return False
    if any(git_word(p) and p != "git" for p in parts):
        return True   # a glob that may run git (`gi?`, `/usr/bin/gi[t]`): its words cannot be followed
    if seg.head == "xargs" and "git" in parts and any(re.match(r"^-(?:[IJi]|-replace)", w) for w in words[1:]):
        return True   # `xargs -J %`/`-I %` splice stdin words into git's own arguments (5s round 8)
    # A `git` run behind something (a wrapper whose flag takes a value, `timeout`, `xargs`): its
    # subcommand, found over words not split on `=` (an option value is no subcommand), must be a
    # visible builtin, as for a `git` head (5s rounds 6-7).
    raw = [w for tok in words for w in re.split(r"[\s;&|()!'\"`]+", tok) if w]
    for i, w in enumerate(raw):
        if os.path.basename(w).lower() == "git":
            j = i + git_globals(raw[i:], os.sep)[2]
            if j >= len(raw) or raw[j] not in git_commands():
                return True
    return False


_git_commands = []


def git_commands():
    """git's builtins (`git --list-cmds=builtins`, run once from `/`), or an empty set when git cannot
    say: then every subcommand counts as unknown. Only builtins: a `main`/`others` name is a file git
    finds at run time (`--exec-path`, GIT_EXEC_PATH, PATH change that) and falls back to an alias
    when it is missing (5s round 5; owner: builtins only, so `git submodule`, `bisect`, `lfs` are
    the human's)."""
    if not _git_commands:
        try:
            r = subprocess.run(["git", "--list-cmds=builtins"], cwd=os.sep,
                               capture_output=True, text=True, timeout=2)
            _git_commands.append(set(r.stdout.split()) if r.returncode == 0 else set())
        except (OSError, subprocess.SubprocessError):
            _git_commands.append(set())
    return _git_commands[0]


def alias_reaches_config(seg):
    """The subcommand of a `git` segment is not a real git command, so it is an alias (or nothing):
    an alias can stand for `config` or a shell, and where git reads it from (the repo, `--git-dir`,
    an include, `--config-env`, GIT_CONFIG_*, a write earlier in the same command) cannot be followed
    (5s rounds 3-4). Git never lets an alias shadow a real command, so those pass."""
    words = seg.head_words
    i = git_globals(words, seg.cwd)[2]
    return i < len(words) and not words[i].startswith("-") and words[i] not in git_commands()


def seg_env(seg):
    """The env a segment's command sees: exported earlier, prefixed, and after an `env` wrapper."""
    env = {**getattr(seg, "exported", {}), **seg.env}
    for w in seg.words[:len(seg.words) - len(seg.head_words)]:
        if re.match(r"^[A-Za-z_]\w*=", w):
            k, v = w.split("=", 1)
            env[k] = v
    return env


def git_globals(words, base, git_dir=None):
    """(directory after `-C`s (None when a variable hides it), `--git-dir`, index of the
    subcommand) for the words of a `git ...` segment."""
    i = 1
    while i < len(words):
        a, nxt = words[i], words[i + 1] if i + 1 < len(words) else ""
        if a == "-C":
            base = expand(nxt, base) if base else None
            i += 1
        elif a == "--git-dir":
            git_dir, i = nxt, i + 1
        elif a.startswith("--git-dir="):
            git_dir = a.split("=", 1)[1]
        elif a in GIT_VALUE_OPTIONS:
            i += 1
        elif not a.startswith("-"):
            break
        i += 1
    return base, git_dir, i


def scope_word(word):
    return long_option(word, "--global", 4) or long_option(word, "--system", 4)


def global_scope_hint(command):
    """A command that may write the global or system git config in a way git_config_writes cannot
    follow (5s round 2): its text pairs a `git` word with a `--global`/`--system` word (or prefix),
    and it holds a substitution, a `git` run by something other than a plain read (`xargs`,
    `timeout`), or a `git` segment with such a word that is not a literal `git config` read (an
    alias set in a repo, by GIT_CONFIG_* or `--config-env`, can stand for `config`)."""
    words = [w for w in re.split(r"[\s'\"`;&|()<>=]+", command) if w]
    if not any(scope_word(w) for w in words) or not any(os.path.basename(w).lower() == "git" for w in words):
        return False
    if UNSAFE.search(command):
        return True
    try:
        segs = build_segments(command, os.sep)[0]
    except ValueError:
        return True
    for seg in segs:
        tokens = [w for t in seg.words for w in re.split(r"[\s=]+", t) if w]
        if seg.head.lower() == "git":
            i = git_globals(seg.head_words, os.sep)[2]
            read = seg.head_words[i:i + 1] == ["config"] and config_is_read(seg.head_words[i + 1:])
            if any(scope_word(w) for w in tokens) and not read:
                return True
        elif seg.head not in NON_EXEC_HEADS and any(os.path.basename(w).lower() == "git" for w in tokens):
            return True
    return False


def git_config_writes(command, cwd, depth=0):
    """[GitConfigWrite] for each `git config` segment of `command` that is not a read
    (config_is_read), the `-c` string of a shell and an `eval` included (three levels deep), and one
    with scope OPAQUE for each segment opaque_git_config flags. A command shlex cannot tokenize has
    none here."""
    try:
        segs = build_segments(command, cwd)[0]
    except ValueError:
        return []
    out = []
    for seg in segs:
        words = seg.head_words
        payload = shell_payload(words)
        if payload is not None:
            if depth < 3:
                out += git_config_writes(payload, seg.cwd, depth + 1)
            continue
        if opaque_git_config(seg):
            out.append(GitConfigWrite(OPAQUE, None, [UNKNOWN]))
            continue
        if seg.head.lower() != "git":
            continue
        env = seg_env(seg)
        base, git_dir, i = git_globals(words, seg.cwd, env.get("GIT_DIR"))
        if words[i:i + 1] != ["config"] or config_is_read(words[i + 1:]):
            continue
        args = words[i + 1:]
        scope, file = None, env.get("GIT_CONFIG")
        for j, a in enumerate(args):
            if long_option(a, "--global", 4) and "=" not in a:
                scope = "global"
            elif long_option(a, "--system", 4) and "=" not in a:
                scope = "system"
            elif a == "-f" or (long_option(a, "--file", 5) and "=" not in a):
                file = args[j + 1] if j + 1 < len(args) else UNKNOWN
            elif long_option(a, "--file", 5):
                file = a.split("=", 1)[1]
        if file is not None:
            file = (expand(file, base) if base and file else None) or UNKNOWN
        dirs = [base if git_dir is None else git_dir]
        if env.get("GIT_COMMON_DIR") is not None:
            dirs.append(env["GIT_COMMON_DIR"])
        repos = [(expand(d, base) if base and d else None) or UNKNOWN for d in dirs]
        out.append(GitConfigWrite(scope, file, repos))
    return out
