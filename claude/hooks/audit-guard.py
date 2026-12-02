#!/usr/bin/env python3
"""Deterministic backstop for the review skills.

Rules in CLAUDE.md and feature-workflow tell the agent to run these skills. Those are
conventions — they depend on the model complying. This hook is the part that does not:
the harness runs it regardless of what the model noticed, and regardless of whether the
developer remembered the skill exists.

Two enforcement levels, matched to how precise the trigger signal is:

  block    A path signal that is unambiguous (a migration, an auth controller). The Stop
           hook refuses to end the turn until the skill has run. Highest cost if missed.
           security-audit is the exception inside a git checkout: there PreToolUse refuses
           `git commit`, `git push` and `gh pr create` instead, and Stop only reminds, so a
           multi-turn fix session pays one audit per commit batch, not one per turn. An edit
           outside any checkout has no commit to gate, so Stop still blocks on it. That debt is
           kept per checkout as well as per session (ledger_path), so a /clear -- a new session id
           in the same checkout -- does not drop it; it is paid off by an audit run after the
           checkout's last edit, seen at a commit or Stop whose `cwd` is in that checkout or in
           the session that made the edit.
  notify   A content heuristic that can be wrong (a query near a loop). Injects context
           at PostToolUse so the agent is told every time, but never holds the turn
           hostage — a false positive you cannot dismiss is how a gate dies.

An audit counts only if the skill ran AFTER the last triggering edit, so a stale audit
from earlier in the session does not satisfy the gate.

Fails OPEN on any error, matching block-edits-on-main.py — it must never wedge a session.

Escape hatches, in order of preference (2-4 are the HUMAN's, not the agent's; refusals no longer
print them and gate-state-guard.py denies the agent writing the state dir):
  1. Run the skill (the intended path).
  2. touch "$STATE/<session_id>.skip.<skill>"  — silence ONE skill for SKIP_TTL_SECONDS.
  3. touch "$STATE/<session_id>.skip"          — silence all of them for SKIP_TTL_SECONDS.
  4. CLAUDE_AUDIT_SKIP=1 in the environment    — disable the gate entirely.
Only the LAUNCH environment counts for 4, for CLAUDE_AUDIT_STATE_DIR and for CLAUDE_AUDIT_RETRY_SECONDS:
a settings file's `env` reaches the hooks as the same variables, so settings_sources.launch_env ignores
one any settings file of the project dirs or the user sets (or that cannot be read), and the block says
so. A Stop whose transcript cannot be read, is empty, or is shorter than at the last check cannot show
that an audit ran, so it blocks (within MAX_BLOCKS) like an audit never run.
RESIDUAL: forged rows. The audit count is read from the session transcript, which this hook trusts as
written: an appended inline Skill row or `<task-notification>` row makes an audit count, and a notice
carries no provenance the hook can check (the harness offers none). gate-state-guard.py now denies the
agent's own transcript writes (Edit-family, MCP, Bash per the spec §3 rule, `~/.claude/projects/`
outside a project's `memory/`), so what remains is a row written by an opaque script (a path built from
variables, a script written elsewhere) and a notice with no provenance. Both still count. This is a
speed bump against drift, not a boundary; closing it needs a harness-signed transcript.
Per-skill overrides exist so that one noisy gate cannot silently disable the others.
After MAX_BLOCKS refusals it releases on its own, so it can never trap you in a loop.

A silencer EXPIRES. It was scoped to "this session", but a session is not a unit of time:
sessions here routinely live for days and across many branches, so "just for now" silently
became "for the rest of the week" — measured, a security-audit skip stayed on for twelve
hours across a session boundary nobody noticed. The file now ages out after
SKIP_TTL_SECONDS and is deleted, so a gate turned off on purpose comes back on its own.
Re-touch the file if you genuinely still want it off; that is a decision, not an oversight.
"""
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import settings_sources as ss  # noqa: E402
except Exception:   # a helper that cannot load: every settings-sourceable var is ignored
    ss = None

PAYLOAD = {}      # the hook payload main() read, for launch_env
LAUNCH = {}       # var -> (value, why-ignored), one lookup per var
IGNORED = []      # why a silencer was ignored, for the block message


def launch_env(var):
    """`var` only when it came from the launch environment, never from a settings file
    (settings_sources.launch_env); without the helper no value is trusted."""
    if var not in LAUNCH:
        try:
            LAUNCH[var] = ss.launch_env(var, PAYLOAD)
        except Exception:   # also ss being None
            LAUNCH[var] = (None, f"{var} is ignored: a settings file could not be ruled out"
                           if var in os.environ else "")
        if LAUNCH[var][1] and LAUNCH[var][1] not in IGNORED:
            IGNORED.append(LAUNCH[var][1])
    return LAUNCH[var][0]


MAX_BLOCKS = 2
# How long a `.skip` file silences a gate. Long enough to cover a working block without
# re-touching it; short enough that it cannot outlive the reason it was created.
SKIP_TTL_SECONDS = 4 * 3600
EDIT_TOOLS = {"Edit", "Write", "NotebookEdit", "MultiEdit"}
# Before blocking, Stop waits this long and re-reads the transcript once. The record of an audit
# that ran moments earlier can reach the file after the hook has already read it (an audit
# 4s before a block; a replay of the same state released). Only paid
# when about to block; well inside the hook's 10s timeout.
RETRY_SECONDS = 2.0
# The hook's timeout in settings.json is 10s: the wait plus a second read of the transcript must
# stay well under it, so the wait is capped at half.
RETRY_MAX_SECONDS = 5


def clamp_retry(raw):
    """The retry wait in seconds from CLAUDE_AUDIT_RETRY_SECONDS: a finite number above 0 and at most
    5, else the default (`nan`, `inf`, a negative number and text made time.sleep
    raise, which released the gate)."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return RETRY_SECONDS
    return v if math.isfinite(v) and 0 < v <= RETRY_MAX_SECONDS else RETRY_SECONDS

# A query-ish call and a loop-ish construct in the same written text. Deliberately narrow:
# the classic N+1 is far better caught by reading a plan (feature-workflow gate 2d) or by
# /code-review at phase 6 than by grepping a diff. This is a safety net, not the main net.
QUERY_RE = r"\.where\(|\.find\(|\.find_by|\.pluck\(|\.joins\(|\.includes\(|\bSELECT\s|\.all\b"
LOOP_RE = r"\.each\b|\.map\b|\.flat_map\b|\bfor\s+\w+\s+in\b|\bwhile\b"

# The constraint surface of a model file: associations, validations, enums, callbacks and column
# constraints (Rails), field and constraint declarations (Django, SQLAlchemy, Sequelize, TypeORM).
# A model edit owes data-integrity only when one of these is added OR removed -- phase-5
# data-integrity ran ~33 times on model edits for one minor finding, because a scope or a method is
# not the constraint surface. Options are listed on their own because an edit to a continuation
# line (`  optional: false`) carries no association or validation keyword.
CONSTRAINT_RE = (
    r"\b(belongs_to|has_many|has_one|has_and_belongs_to_many|enum|counter_cache|inverse_of)\b",
    r"\b(has_one_attached|has_many_attached|accepts_nested_attributes_for)\b",
    r"\bvalidates?(_\w+)?\b",
    r"\b(before|after|around)_(validation|save|create|update|destroy|commit|rollback)(_commit)?\b",
    r"\b(dependent|null|nullable|default|server_default|unique|unique_together|constraints|"
    r"foreign_key|primary_key|touch|optional|required|uniqueness|presence|length|inclusion|"
    r"numericality|allow_nil|allow_blank|ondelete|onDelete|allowNull|index)\s*[:=]",
    r"\b\w*Field\(|\b(ForeignKey|UniqueConstraint|CheckConstraint|on_delete)\b",
    r"\b(Column|relationship|mapped_column)\(",
    r"\.(hasMany|hasOne|belongsTo|belongsToMany)\(",
    r"@(ManyToOne|OneToMany|OneToOne|ManyToMany|Column|PrimaryGeneratedColumn|Unique|Index)\b",
)

# ---------------------------------------------------------------------------
# The whole sensitivity surface. Tune here if a gate proves noisy in your repos.
# ---------------------------------------------------------------------------
REQUIREMENTS = [
    {
        "skill": "security-audit",
        "enforce": "block",
        "why": "auth / money / secrets surface",
        "tools": EDIT_TOOLS,
        # NB: `migration` and `schema` deliberately live under data-integrity instead,
        # so an ordinary migration does not also owe a security audit. One on a payments
        # table still matches `payment` here and correctly owes both.
        "paths": ("auth", "session", "login", "signin", "sign_in", "signup", "sign_up",
                  "password", "passwd", "token", "jwt", "oauth", "saml",
                  "crypto", "encrypt", "decrypt", "secret", "credential", "signature",
                  "permission", "policy", "policies", "role", "acl", "tenant", "guard",
                  "admin", "payment", "billing", "invoice", "subscription", "charge",
                  "checkout", "webhook", "middleware", "routes"),
        "suffixes": (".env", ".tf", ".tfvars", ".pem", ".key"),
        # audit-guard.json is matched by name, before any ignore term is cut: see load_ignores().
        "basenames": ("dockerfile", "docker-compose.yml", "docker-compose.yaml", "nginx.conf",
                      "audit-guard.json"),
    },
    {
        "skill": "data-integrity",
        "enforce": "block",
        "why": "schema or migration change",
        "tools": EDIT_TOOLS,
        "paths": ("db/migrate", "migrations/", "schema.rb", "structure.sql", ".prisma"),
    },
    {
        "skill": "data-integrity",
        "enforce": "block",
        "why": "model constraint change",
        "tools": EDIT_TOOLS,
        "paths": ("app/models/", "/models/"),
        "signal_any": CONSTRAINT_RE,
    },
    {
        "skill": "migration-safety",
        "enforce": "block",
        "why": "migration — locking, backfill and reversibility",
        "tools": EDIT_TOOLS,
        "paths": ("db/migrate", "migrations/"),
    },
    {
        "skill": "observability",
        "enforce": "notify",
        "why": "new endpoint, job or service",
        "tools": {"Edit", "Write", "MultiEdit"},
        "paths": ("app/controllers/", "app/jobs/", "app/workers/", "app/services/", "/api/"),
        "content_any": (r"\bdef\s+\w+", r"ApplicationJob", r"Sidekiq::Worker",
                        r"<\s*ApplicationController"),
    },
    {
        "skill": "performance-review",
        "enforce": "notify",
        "why": "a query and a loop in the same change",
        "tools": {"Edit", "Write", "MultiEdit"},
        "content_all": (QUERY_RE, LOOP_RE),
    },
]


def allow():
    sys.exit(0)


def block(msg):
    print(msg, file=sys.stderr)
    sys.exit(2)


def state_dir():
    d = launch_env("CLAUDE_AUDIT_STATE_DIR") or os.path.expanduser("~/.claude/.audit-state")
    os.makedirs(d, exist_ok=True)
    return d


def safe_session(raw):
    """Session ids are validated before use in filenames (<session>.json, its .tmp,
    <session>.skip and <session>.skip.<skill>); invalid ids are hashed so they never escape the
    state dir.

    Each hook in this directory is standalone -- a broken sibling import must never stop a gate
    from running -- so this validator is repeated rather than shared. It is NOT a copy of
    session-hygiene.py's: that one collapses a rejected id to a flat "unknown", which is fine
    there (worst case, one missed notice) and would be wrong here for the reason above. Do not
    "re-sync" the two into agreement; the divergence is the point.
    """
    v = str(raw or "")
    if not v or len(v) > 128 or not all(c.isalnum() or c in "._-" for c in v) or v.strip(".") == "":
        return "unknown-" + hashlib.sha256(v.encode("utf-8", "replace")).hexdigest()[:16]
    return v


def state_path(session):
    return os.path.join(state_dir(), f"{session}.json")


def written_text(ti):
    """Whatever text this tool call actually wrote, across tool shapes."""
    parts = []
    for k in ("content", "new_string", "new_source"):
        v = ti.get(k)
        if isinstance(v, str):
            parts.append(v)
    edits = ti.get("edits")
    if isinstance(edits, list):
        for e in edits:
            if isinstance(e, dict) and isinstance(e.get("new_string"), str):
                parts.append(e["new_string"])
    return "\n".join(parts)


def changed_text(ti):
    """The lines this tool call added or removed, or None when it carries no text at all. For an
    Edit that is the lines only one side of old_string/new_string has, counting repeats --
    removing a validation is a constraint change too, and an association that is only unchanged
    context is not. A Write or notebook cell has no old side: all of it."""
    parts = [ti[k] for k in ("content", "new_source") if isinstance(ti.get(k), str)]
    seen = bool(parts)
    edits = ti.get("edits")
    pairs = [ti] + ([e for e in edits if isinstance(e, dict)] if isinstance(edits, list) else [])
    for p in pairs:
        old, new = p.get("old_string"), p.get("new_string")
        seen = seen or isinstance(old, str) or isinstance(new, str)
        old = Counter(old.splitlines() if isinstance(old, str) else [])
        new = Counter(new.splitlines() if isinstance(new, str) else [])
        parts += list(((old - new) + (new - old)).elements())
    return "\n".join(parts) if seen else None


# Extensions whose PATH cannot itself carry a security surface. A .md is prose: the content
# requirements still see it, only the keyword-in-path ones are skipped. This is what stopped a
# memory note called `no-edits-on-main-guard.md` from firing the blocking tier.
#
# `.txt` is deliberately NOT here. It looks like prose and is not: plaintext is exactly where
# secrets get parked, so `credentials.txt` or `token.txt` must keep owing an audit on its name.
PROSE_SUFFIXES = (".md", ".rst")


def repo_relative(fp):
    return locate(fp)[1]


def locate(fp):
    """(checkout root, `fp` relative to it) -- or (None, `fp` unchanged) when it is not in one.

    The keywords are matched against this, not the absolute path. Absolute paths carry the branch
    name -- a worktree at ~/worktrees/dotfiles/fix/guard-covers-dotfiles made every one of the 137
    tracked files in that repo owe a blocking security audit, purely because the BRANCH was named
    after what it fixed.

    Falls back to the full path on any failure, which keeps the old over-blocking behaviour rather
    than silently under-blocking -- the conservative direction for a gate.
    """
    d = fp if os.path.isdir(fp) else os.path.dirname(fp)
    try:
        r = subprocess.run(["git", "-C", d, "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=5)
        root = r.stdout.strip()
        if r.returncode != 0 or not root:
            return None, fp
        # realpath BOTH sides: on macOS `git` reports /private/var/... while the payload carries
        # /var/..., and relpath across that symlink produces a ../.. path that looks like an escape.
        rel = os.path.relpath(os.path.realpath(fp), os.path.realpath(root))
        if rel.startswith(".."):
            return None, fp
        # Re-anchor with a leading slash: two patterns are written "/models/" and "/api/", and they
        # only ever matched because the path was absolute. Without this, relativizing turns the
        # BLOCK-tier data-integrity requirement silently off for any repo with a top-level models/.
        return root, "/" + rel
    except Exception:
        return None, fp


def git_ignored(fp):
    """True when git ignores `fp` (a `.env`, a key): it never reaches a commit. Errs toward True,
    which keeps the Stop block."""
    try:
        # check-ignore reads the index, which runs a repo-configured fsmonitor command: never here.
        return subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", os.path.dirname(fp),
                               "check-ignore", "-q", fp],
                              capture_output=True, timeout=5).returncode != 1
    except Exception:
        return True


def load_ignores(root):
    """{skill: [term, ...]} from <root>/.claude/audit-guard.json, lowercased.

    A repo's own domain can collide with a keyword: an app with a ReadingSession model had
    "session" make 73 of its 81 matching files owe a blocking security audit. A listed term is
    cut out of the path before that skill's keywords are matched, so `reading_sessions_controller`
    stops matching "session" while `reading_session_auth` still matches "auth".

    The file is tracked, so an ignore is a reviewed decision; editing it owes security-audit
    itself. That match is on its basename, never a keyword: the hook runs after the write and
    reads the NEW file, so a keyword match could be cut by the very edit it should gate.
    Anything malformed is treated as no file: the gate fires.
    """
    if not root:
        return {}
    try:
        with open(os.path.join(root, ".claude", "audit-guard.json")) as f:
            raw = json.load(f).get("ignore", {})
        return {skill: [t.lower() for t in terms if isinstance(t, str) and t]
                for skill, terms in raw.items() if isinstance(terms, list)}
    except Exception:
        return {}


def path_hit(req, low, base, ignore=()):
    if "paths" not in req and "suffixes" not in req and "basenames" not in req:
        return None  # this requirement does not constrain by path
    if base in req.get("basenames", ()):
        return True
    if low.endswith(tuple(req.get("suffixes", ()))) if req.get("suffixes") else False:
        return True
    for term in ignore:
        low = low.replace(term, "")
    return any(p in low for p in req.get("paths", ()))


def matches(req, fp, text, tool, rel=None, ignore=(), changed=None):
    """`rel` is repo_relative(fp), computed ONCE by the caller. Resolving it per requirement meant
    five `git rev-parse` subprocesses per edit for an identical answer -- measured 19ms -> 67ms --
    and five independent timeout=5 calls, so a wedged git could stall the hook for 25s.
    `ignore` is this requirement's terms from load_ignores(); `changed` is changed_text()."""
    if tool not in req["tools"]:
        return False
    # Keywords are matched against the path RELATIVE to the checkout, so a branch or session
    # directory name cannot trigger them. Prose skips the path requirements entirely.
    if rel is None:
        rel = repo_relative(fp)
    low = rel.lower()
    if low.endswith(PROSE_SUFFIXES) and ("paths" in req or "basenames" in req):
        # Prose does not satisfy a PATH requirement, full stop. An earlier draft let a requirement
        # that also has a content test fall through to that test -- which is backwards: it made
        # `observability` MORE likely to fire on a .md under app/controllers/, not less. A
        # content-only requirement (performance-review has no `paths`) is unaffected either way,
        # because this branch never applies to it.
        hit = False
    else:
        hit = path_hit(req, low, os.path.basename(low), ignore)
    if hit is False:
        return False
    if "content_any" in req:
        if not text or not any(re.search(p, text) for p in req["content_any"]):
            return False
    if "content_all" in req:
        if not text or not all(re.search(p, text) for p in req["content_all"]):
            return False
    if "signal_any" in req:
        # Unlike content_any, a call carrying no text at all still owes the audit: the gate cannot
        # see what changed, so it errs toward blocking.
        if changed is not None and not any(re.search(p, changed) for p in req["signal_any"]):
            return False
    return True


def load_state(session):
    try:
        with open(state_path(session)) as f:
            s = json.load(f)
        return s if isinstance(s, dict) else None
    except Exception:
        return None


def save_state(session, s):
    tmp = state_path(session) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, state_path(session))


def ledger_key(root):
    return hashlib.sha256(os.path.realpath(root).encode("utf-8", "replace")).hexdigest()[:16]


def ledger_path(key):
    """The checkout's own record of owed COMMIT_GATED skills, by ledger_key. Session state dies with
    /clear (a new session id); this outlives it. A subdirectory, so no session id can name the same
    file. A key that is not 16 hex digits (read back from session state) names no file."""
    if not re.fullmatch(r"[0-9a-f]{16}", str(key)):
        raise ValueError("bad ledger key")
    d = os.path.join(state_dir(), "checkouts")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{key}.json")


def load_ledger(path):
    """{skill: entry} for the COMMIT_GATED skills a checkout owes; anything malformed is none."""
    try:
        with open(path) as f:
            raw = json.load(f)
        return {sk: e for sk, e in raw.items() if sk in COMMIT_GATED and isinstance(e, dict)
                and isinstance(e.get("ts"), (int, float)) and isinstance(e.get("files"), list)}
    except Exception:
        return {}


def update_ledger(path, change):
    """Rewrite a checkout's ledger as change(current) under an exclusive lock, with a temp file of
    its own: an edit's hook and a commit's or Stop's hook can run at once, and an unlocked
    read-modify-write, or a shared temp name, lost or corrupted the other's entry."""
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        new = change(load_ledger(path))
        if new is None:
            return
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(new, f)
        os.replace(tmp, path)


def checkout_of(cwd):
    """The checkout root `cwd` is in, else None. An empty cwd is none: `git -C ''` is the hook's own."""
    return locate(cwd)[0] if isinstance(cwd, str) and cwd else None


# A `context: fork` skill (security-audit) runs in the background: its tool_result only says it
# launched, and its result arrives later as a <task-notification> naming the same tool-use-id.
# Counting the launch would release the gate before, or without, any audit -- a fork that
# returns "⚪ not run" for a missing input did no audit at all.
FORKED_MARK = "forked execution"
# A fork with no notice after this long was killed, not slow: an audit takes minutes.
INFLIGHT_MAX_SECONDS = 30 * 60
NOT_RUN_MARK = "⚪ not run"
# A completed fork counts only if its result carries an audit verdict. Fails closed: a not-run,
# a crash message or any wrapping of either has no verdict, while a real audit that merely
# quotes the not-run marker still has one.
VERDICT_MARKS = ("🟢", "🔴")
NOTICE_BLOCK_RE = re.compile(r"<task-notification>(.*?)</task-notification>", re.S)
NOTICE_TID_RE = re.compile(r"<tool-use-id>\s*(\S+?)\s*</tool-use-id>")
NOTICE_STATUS_RE = re.compile(r"<status>\s*(\w+)\s*</status>")


def notices_in(content):
    """{tool-use-id: counts?} from a harness notice's text, else {}.

    The caller passes only a harness row's text: a user row's content, or a harness
    queued_command attachment's prompt (see queued_notice). Either must be a string opening
    with <task-notification>. Notice-shaped text anywhere else -- the assistant's own words, a system-reminder
    echoing a file or diff (this hook's tests hold such strings) -- is not."""
    if not isinstance(content, str) or not content.lstrip().startswith("<task-notification>"):
        return {}
    found = {}
    for block in NOTICE_BLOCK_RE.findall(content):
        tid, status = NOTICE_TID_RE.search(block), NOTICE_STATUS_RE.search(block)
        if tid and status:  # a status-less progress note is not an outcome
            found[tid.group(1)] = (status.group(1) == "completed"
                                   and any(m in block for m in VERDICT_MARKS))
    return found


def queued_notice(obj):
    """The notice text of a harness notice delivered mid-turn, else None.

    A notice that arrives while the session is busy is written as a queued_command attachment,
    not a user row (checked live). Prompts you queue and subagent hand-backs (model
    output) share that row type, so only the harness's own commandMode and origin count."""
    att = obj.get("attachment")
    if obj.get("type") != "attachment" or not isinstance(att, dict):
        return None
    origin = att.get("origin")
    if (att.get("type") == "queued_command" and att.get("commandMode") == "task-notification"
            and isinstance(origin, dict) and origin.get("kind") == "task-notification"):
        return att.get("prompt")
    return None


class Unverifiable(Exception):
    """The transcript cannot vouch for an audit: it is missing, unreadable, empty, or shorter than at
    the last check. `size` is its size when it could be read, else None."""

    def __init__(self, size=None):
        super().__init__("transcript cannot vouch for an audit")
        self.size = size


def audits_from(transcript_path, last_size=0):
    """({skill: latest epoch of a run that counts}, {skill: latest epoch of a fork in flight}, size).

    An inline Skill call counts when invoked. A forked one counts only once its notice says
    `completed` with a verdict; until a notice arrives it is in flight. Only the skill named exactly
    `security-audit` is that skill. Raises Unverifiable when the transcript is missing, unreadable,
    empty or shorter than `last_size`, the size seen at the last check."""
    if not transcript_path:
        raise Unverifiable()
    try:   # opened without blocking on a FIFO, and judged on the descriptor, not on the path
        fd = os.open(transcript_path, os.O_RDONLY | os.O_NONBLOCK)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise Unverifiable()
        f = os.fdopen(fd, errors="replace")
    except OSError:
        raise Unverifiable() from None
    calls, forked, notices = [], set(), {}
    with f:
        size = st.st_size
        if size == 0 or size < last_size:
            raise Unverifiable(size)
        for line in f:
            line = line.strip()
            if not line or ("Skill" not in line and "task-notification" not in line):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            msg = obj.get("message") or {}
            content = msg.get("content")
            if obj.get("type") == "user" and msg.get("role") == "user":
                notices.update(notices_in(content))
            notices.update(notices_in(queued_notice(obj)))
            parts = content if isinstance(content, list) else []
            for i in parts:
                if (isinstance(i, dict) and i.get("type") == "tool_result"
                        and FORKED_MARK in str(i.get("content", ""))):
                    forked.add(i.get("tool_use_id"))
            skills = [(i.get("id"), str((i.get("input") or {}).get("skill", "")))
                      for i in parts
                      if isinstance(i, dict) and i.get("type") == "tool_use"
                      and i.get("name") == "Skill"]
            if not skills:
                continue
            try:
                epoch = datetime.fromisoformat(
                    str(obj.get("timestamp")).replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            for tid, sk in skills:
                name = sk.strip()   # exactly: `x:security-audit` is another skill's name
                if name:
                    calls.append((tid, name, epoch))
    seen, inflight = {}, {}
    for tid, name, epoch in calls:
        if tid in forked and tid not in notices:
            if time.time() - epoch > INFLIGHT_MAX_SECONDS:
                continue  # killed without a notice (an interrupt): no audit, gate stays owed
            bucket = inflight
        elif tid in forked and not notices[tid]:
            continue
        else:
            bucket = seen
        if name not in bucket or epoch > bucket[name]:
            bucket[name] = epoch
    return seen, inflight, size


# Silencers that aged out during this invocation, so the block message can say so. A gate
# that comes back without explanation reads as a bug; one that says why reads as a design.
EXPIRED = []


def inside_state(path):
    """Guard the delete below: session_id arrives in the payload and is interpolated into
    the filename, so a traversing id ("../../x") would otherwise aim os.remove anywhere on
    disk. Exploiting it needs control of the harness payload, but a delete primitive in the
    file that IS the security backstop is not worth leaving open for two lines."""
    d = os.path.realpath(state_dir())
    return os.path.commonpath([d, os.path.realpath(path)]) == d


def live_skip(path):
    """True while this silencer is inside its TTL. Past it, delete it and return False."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    if time.time() - st.st_mtime <= SKIP_TTL_SECONDS:
        return True
    try:
        if inside_state(path):
            os.remove(path)
    except (OSError, ValueError):
        pass  # a skip we cannot delete is still expired; it just gets re-checked next time
    # Named by the gate it silenced, never by the file: the message must not show the recipe.
    name = os.path.basename(path).partition(".skip.")[2] or "all gates"
    if name not in EXPIRED:
        EXPIRED.append(name)
    return False


def silenced(session, skill):
    if launch_env("CLAUDE_AUDIT_SKIP") == "1":
        return True
    d = state_dir()
    # Both are evaluated, never short-circuited: an expired file must be cleaned up even
    # when the other silencer is still live, or it lingers to confuse the next session.
    live_all = live_skip(os.path.join(d, f"{session}.skip"))
    live_one = live_skip(os.path.join(d, f"{session}.skip.{skill}"))
    return live_all or live_one


def handle_post_tool_use(data):
    tool = data.get("tool_name", "")
    ti = data.get("tool_input", {}) or {}
    fp = ti.get("file_path") or ti.get("notebook_path") or ""
    if not fp:
        allow()
    text = written_text(ti)
    changed = changed_text(ti)

    session = safe_session(data.get("session_id"))
    s = load_state(session) or {}
    owed = s.get("owed") if isinstance(s.get("owed"), dict) else {}

    notify_now, ledgered = [], []
    root, rel = locate(fp)   # resolved ONCE, not per requirement
    unshipped = None         # outside any checkout, or gitignored there: no commit will gate it
    ignores = load_ignores(root)
    for req in REQUIREMENTS:
        if not matches(req, fp, text, tool, rel, ignores.get(req["skill"], ()), changed):
            continue
        skill = req["skill"]
        if silenced(session, skill):
            continue
        entry = owed.get(skill) or {"files": []}
        base = os.path.basename(fp)
        files = [f for f in entry.get("files", []) if f != base] + [base]
        now = time.time()
        if unshipped is None:
            unshipped = root is None or git_ignored(fp)
        # The last edit no commit will gate (see `unshipped`), so Stop keeps blocking on it.
        owed[skill] = {"ts": now, "files": files[-10:], "why": req["why"], "enforce": req["enforce"],
                       "outside_ts": now if unshipped else entry.get("outside_ts")}
        if skill in COMMIT_GATED and not unshipped:
            ledgered.append((skill, req["why"], now))
        if req["enforce"] == "notify":
            notify_now.append((skill, req["why"], base))

    if ledgered:   # the session remembers the checkout, to pay it off from any cwd (enforce)
        key = ledger_key(root)
        keys = s.get("ledgers") if isinstance(s.get("ledgers"), list) else []
        s["ledgers"] = ([k for k in keys if k != key] + [key])[-20:]

    if owed:
        s["owed"] = owed
        s.setdefault("blocks", 0)
        s["blocks"] = s["commit_blocks"] = 0  # a new triggering edit reopens both gates
        try:
            save_state(session, s)
        except Exception:
            allow()

    if ledgered:   # the checkout owes it too, so a /clear does not drop it
        base = os.path.basename(fp)

        def record(led):
            for skill, why, now in ledgered:
                prev = [f for f in (led.get(skill) or {}).get("files", []) if f != base]
                led[skill] = {"ts": now, "files": (prev + [base])[-10:], "why": why,
                              "enforce": "block"}
            return led

        try:
            update_ledger(ledger_path(key), record)
        except Exception:
            pass

    if notify_now:
        lines = [f"`{sk}` — {why} (`{base}`)" for sk, why, base in notify_now]
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": (
                "Automatic gate: this edit matched " + str(len(lines)) + " review skill(s) you "
                "should run on it before finishing:\n- " + "\n- ".join(lines) +
                "\nThese are advisory (they will not block the turn), but they are part of the "
                "definition of done — run them now rather than deferring."),
        }}))
    allow()


# Inside a checkout, these skills are owed before the change leaves the worktree, not at every turn
# end: a multi-turn fix session paid one audit per turn. Stop only reminds about them there.
COMMIT_GATED = ("security-audit",)
# (program, words after its options) for the commands that carry a change out of the worktree.
GATED_COMMANDS = (("git", ("commit",)), ("git", ("push",)), ("gh", ("pr", "create")))
ASSIGN_RE = re.compile(r"^[A-Za-z_]\w*=")
# Each program's options that take the next word as their value, so it is not read as the command.
VALUE_OPTS = {"git": ("-c", "-C", "--git-dir", "--work-tree", "--namespace"), "gh": ("-R", "--repo")}
# Words that run the rest of the segment as a command: {wrapper: its options that take a value}.
# `timeout` also takes one positional word, its duration.
WRAPPERS = {"env": ("-u", "-S"), "command": (), "sudo": ("-u", "-g"), "nohup": (), "time": (),
            "exec": (), "xargs": ("-n", "-I"), "nice": ("-n",), "timeout": ("-s", "-k")}
# Shell words that open a segment before its command (`{ git push; }`, `then git push`).
RESERVED = ("{", "}", "!", "if", "then", "else", "elif", "do", "while", "until")
SHELLS = ("sh", "bash", "zsh", "dash")
# A newline after an odd run of backslashes: `\\` before it is a literal backslash, not a join.
CONTINUATION_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\\n")
FALLBACK_RE = re.compile(r"\bgit\b[^;&|\n]*?\b(commit|push)\b|\bgh\b[^;&|\n]*?\bpr\b[^;&|\n]*?\bcreate\b")


def words(rest, prog, n):
    """The first `n` words of `rest` that are not `prog`'s options or their values."""
    out, i = [], 0
    while i < len(rest) and len(out) < n:
        if rest[i].startswith("-"):
            i += 2 if rest[i] in VALUE_OPTS.get(prog, ()) else 1
        else:
            out.append(rest[i])
            i += 1
    return tuple(out)


def gated_command(cmd, depth=0):
    """The gated command `cmd` runs, as text ("git commit"), else None. Every segment counts, after
    `&&`, `||`, `;`, `|`, `&`, a newline or a paren, as does one behind VAR=value, a reserved word
    (`then`, `do`, `{`), a wrapper (env, sudo, timeout, ...), a path to the program, or inside
    `sh -c`. A command shlex cannot split (a heredoc holding an apostrophe is valid bash) falls back
    to a plain search for the words, erring toward refusing. A speed bump, not a parser: `eval` or
    a script passes, and a heredoc line reading `git push` is refused as if it ran."""
    joined = CONTINUATION_RE.sub(r"\1", cmd)   # bash deletes backslash-newline, even mid-word
    try:
        lex = shlex.shlex(joined.replace("\n", ";"), posix=True, punctuation_chars=";&|()")
        lex.whitespace_split = True
        lex.commenters = ""   # `a#b` is one word to bash; shlex would drop the rest of the line
        toks = list(lex)
    except ValueError:
        m = FALLBACK_RE.search(joined)
        return ("git " + m.group(1) if m.group(1) else "gh pr create") if m else None
    segs, cur = [], []
    for t in toks:
        if t and all(c in ";&|()" for c in t):
            segs.append(cur)
            cur = []
        else:
            cur.append(t)
    segs.append(cur)
    for seg in segs:
        while seg:
            head = os.path.basename(seg[0])
            if ASSIGN_RE.match(seg[0]) or seg[0] in RESERVED:
                seg = seg[1:]
            elif head in WRAPPERS:
                seg = seg[1:]
                while seg and seg[0].startswith("-"):
                    seg = seg[2:] if seg[0] in WRAPPERS[head] else seg[1:]
                if head == "timeout":
                    seg = seg[1:]
            else:
                break
        if not seg:
            continue
        prog, rest = os.path.basename(seg[0]), seg[1:]
        if prog in SHELLS:
            script = next((rest[j + 1] for j, t in enumerate(rest[:-1])
                           if t.startswith("-") and not t.startswith("--") and "c" in t), None)
            hit = gated_command(script, depth + 1) if script and depth < 3 else None
            if hit:
                return hit
            continue
        for want, sub in GATED_COMMANDS:
            if prog == want and words(rest, prog, len(sub)) == sub:
                return " ".join((want,) + sub)
    return None


def pending(data, s, session, last, at_commit):
    """(outstanding, advisory, reminders, transcript size or None, whether the transcript could
    vouch, {skill: latest completed run}). A transcript that cannot vouch holds no audit at all.

    At a commit only COMMIT_GATED skills are checked, and a fork still in flight is no audit yet.
    At Stop a COMMIT_GATED skill blocks only for an edit made outside any checkout since its last
    run (an entry from before `outside_ts` existed counts as outside); otherwise it is a reminder."""
    try:
        done, inflight, size = audits_from(data.get("transcript_path") or "", last)
        vouches = True
    except Unverifiable as e:
        done, inflight, size, vouches = {}, {}, e.size, False
    outstanding, advisory, reminders = [], [], []
    for skill, e in s["owed"].items():
        if at_commit and skill not in COMMIT_GATED:
            continue
        if silenced(session, skill):
            continue
        ran = done.get(skill, -1)

        def covered(ts):
            # At Stop, a fork launched after the edit and not yet finished: its notice wakes the
            # session, and the Stop that follows checks it again. Blocking now invites a rerun.
            return ran >= ts or (not at_commit and inflight.get(skill, -1) >= ts)

        if covered(float(e.get("ts", 0))):
            continue
        if e.get("enforce") == "notify":
            advisory.append((skill, e))
        elif at_commit or skill not in COMMIT_GATED:
            outstanding.append((skill, e))
        else:
            cut = e["outside_ts"] if "outside_ts" in e else e.get("ts", 0)
            (outstanding if cut is not None and not covered(float(cut)) else reminders).append((skill, e))
    return outstanding, advisory, reminders, size, vouches, done


def handle_pre_tool_use(data):
    ti = data.get("tool_input")
    cmd = ti.get("command") if data.get("tool_name") == "Bash" and isinstance(ti, dict) else None
    which = gated_command(cmd) if isinstance(cmd, str) else None
    if which:
        enforce(data, which)
    allow()


def handle_stop(data):
    enforce(data, None)


def enforce(data, command):
    """Refuse the Stop (`command` None) or the gated `command` while a skill is outstanding."""
    session = safe_session(data.get("session_id"))
    s = load_state(session)
    try:   # the checkout's debt, which a /clear does not drop
        root = checkout_of(data.get("cwd"))
        here = ledger_key(root) if root else None
        led = load_ledger(ledger_path(here)) if here else {}
    except Exception:
        here, led = None, {}
    if s is None and led:
        s = {}
    if s is None:
        allow()
    owed = dict(s["owed"]) if isinstance(s.get("owed"), dict) else {}
    for skill, e in led.items():   # merged for this check only, never into the session's state
        cur = owed.get(skill)
        try:   # a malformed session entry is none: the checkout's own entry still gates
            cur_ts = float(cur.get("ts", 0))
            cur_files = [f for f in cur.get("files", []) if isinstance(f, str)]
        except Exception:
            cur, cur_ts, cur_files = None, None, []
        files = ([f for f in cur_files if f not in e["files"]] + e["files"])[-10:]
        if cur and cur_ts >= e["ts"]:
            owed[skill] = dict(cur, files=files)
        else:   # the cut from the session only: the checkout records no outside edit
            owed[skill] = dict(e, files=files, outside_ts=None)
            if cur:   # an entry from before outside_ts existed is cut at its own edit
                owed[skill]["outside_ts"] = cur["outside_ts"] if "outside_ts" in cur else cur_ts
    if not owed:
        allow()
    view = dict(s, owed=owed)

    at_commit = command is not None
    # Each refusal point has its own budget: Stop refusals must not release the commit gate.
    counter = "commit_blocks" if at_commit else "blocks"
    blocks = s.get(counter, 0)
    if not isinstance(blocks, int):
        blocks = 0   # a malformed counter must not release the gate
    if blocks >= MAX_BLOCKS:
        allow()

    last = s.get("tsize") if isinstance(s.get("tsize"), int) else 0

    try:
        outstanding, advisory, reminders, size, vouches, done = pending(
            data, view, session, last, at_commit)
        # Only Stop waits for a late audit record: a refused commit is simply retried, and the
        # wait plus a second read must not push the Bash hook chain past its 10s timeout.
        if outstanding and not at_commit:
            time.sleep(clamp_retry(launch_env("CLAUDE_AUDIT_RETRY_SECONDS")))
            outstanding, advisory, reminders, size, vouches, done = pending(
                data, view, session, last, at_commit)
    except Exception:
        allow()  # a bug while checking -> fail open rather than wedge the session

    # A run after a checkout's last edit pays its debt off: this checkout's, and every one this
    # session edited in from another cwd. A silencer or a fork in flight does not.
    keys = [k for k in s["ledgers"] if isinstance(k, str)] if isinstance(s.get("ledgers"), list) else []

    def pay(cur):
        if any(done.get(sk, -1) >= e["ts"] for sk, e in cur.items()):
            return {sk: e for sk, e in cur.items() if done.get(sk, -1) < e["ts"]}
        return None   # nothing paid: leave the file alone

    for key in dict.fromkeys(([here] if here else []) + keys):
        try:
            lpath = ledger_path(key)
            if os.path.exists(lpath):
                update_ledger(lpath, pay)
        except Exception:
            pass

    if size is not None and size != last:
        s["tsize"] = size   # what the next check must not be shorter than
        try:
            save_state(session, s)
        except Exception:
            pass

    if not outstanding:
        commit_blocks = s.get("commit_blocks", 0)
        if reminders and (not isinstance(commit_blocks, int) or commit_blocks < MAX_BLOCKS):
            print(json.dumps({"systemMessage": "Reminder: " + ", ".join(
                f"`{sk}` ({', '.join(e.get('files', [])[:4])})" for sk, e in reminders)
                + " still owed; run it before git commit, git push or gh pr create, which the "
                "audit gate refuses meanwhile."}))
        allow()  # notify-tier alone never blocks

    s[counter] = blocks + 1
    try:
        save_state(session, s)
    except Exception:
        pass

    lines = []
    for skill, e in outstanding:
        files = ", ".join(e.get("files", [])[:4]) or "changed files"
        lines.append(f"  - `{skill}` — {e.get('why','required')} ({files})\n"
                     f"    to skip just this one, ask the human to silence `{skill}`")
    extra = ""
    if advisory:
        extra = ("\nAlso advisory, not blocking: "
                 + ", ".join(f"`{sk}`" for sk, _ in advisory) + ".")
    if EXPIRED:
        extra += ("\nNote: a silencer expired and was removed (" + ", ".join(EXPIRED)
                  + "). Skips last " + str(SKIP_TTL_SECONDS // 3600) + "h by design, so one "
                  "cannot be left on and forgotten. Ask the human to silence it again if they still want it off.")
    if any(sk == "security-audit" for sk, _ in outstanding):
        extra += ("\nA forked security-audit that returned \"" + NOT_RUN_MARK + "\", or ended "
                  "without a verdict, is no audit: re-invoke it with the inputs it named.")
    if not vouches:
        extra += ("\nNote: the session transcript could not be read, is empty, or is shorter than at the "
                  "last check, so no audit in it can be believed.")
    extra += "".join(f"\nNote: {why}." for why in IGNORED)
    head = (f"Blocked `{command}`: this session changed files that must be audited before they "
            "leave the worktree.\n" if at_commit else
            "Blocked: this session made changes that oblige review skills which have not run since.\n")
    block(
        head + "\n".join(lines) + extra +
        "\nRun each skill on the changed code and report its findings. Resolve anything Critical "
        "before finishing. These gates are mandatory by your own rules — not optional."
    )


def main():
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            allow()
    except SystemExit:
        raise
    except Exception:
        allow()
    try:
        PAYLOAD.update(data)
        ev = data.get("hook_event_name", "")
        if ev == "PostToolUse":
            handle_post_tool_use(data)
        elif ev == "PreToolUse":
            handle_pre_tool_use(data)
        elif ev == "Stop":
            handle_stop(data)
        allow()
    except SystemExit:
        raise
    except Exception:
        allow()


if __name__ == "__main__":
    main()
