#!/usr/bin/env python3
"""delivery-log: the record of merged PRs and of the defects traced back to them (escapes).

One JSON object per line in ~/.claude/delivery-log.jsonl (docs/design/2026-12-escape-ledger.md
section 5). escape_scan.py writes it, usage-audit's analyze.py reads it, and both validate
through this module, so the format has exactly one definition.

The log path is the DELIVERY_LOG environment variable or the default, and nothing else: no
option names a file, because `escape-scan add` is allowlisted and an agent reaches every
argument without a permission prompt. A record holds the section 5 fields and no text from a
PR, a commit or a ticket.
"""
import json
import os
import re
from datetime import datetime, timezone

import gate_log   # the gate ids and the branch pattern have one definition

KINDS = ("merged", "escape")
SOURCES = ("revert", "trailer", "jira-bug")
GATE_IDS = gate_log.GATES + ("none-could",)
PRODS = ("yes", "no")

NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
GH_REPO = re.compile(r"[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100}")
SHA = re.compile(r"[0-9a-f]{40}")
JIRA_KEY = re.compile(r"[A-Z][A-Z0-9]{1,9}-\d{1,7}")
NUMBER = re.compile(r"[1-9]\d{0,8}")
ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})")
CONTROL = gate_log.CONTROL

COMMON = ("ts", "kind", "repo", "gh_repo")
MERGED_FIELDS = COMMON + ("pr", "head_branch", "merge_sha", "opened_at", "merged_at")
ESCAPE_FIELDS = COMMON + ("pr", "source", "ref", "fixing_pr", "jira", "gate", "prod",
                          "detected_at")
ESCAPE_REQUIRED = COMMON + ("pr", "source", "ref")
# What makes two records one fact: (gh_repo, pr) for a merge, these four for an escape.
ESCAPE_KEY = ("gh_repo", "pr", "source", "ref")


class DeliveryLogError(Exception):
    """A record that must not be written. The message always names the field."""

    def __init__(self, field, message):
        super().__init__(f"invalid {field}: {message}")


def log_path():
    return os.environ.get("DELIVERY_LOG") or os.path.expanduser("~/.claude/delivery-log.jsonl")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def branch_or_unknown(value):
    """A head branch as stored: itself when it matches the pattern, else `unknown`."""
    if isinstance(value, str) and gate_log.BRANCH.fullmatch(value):
        return value
    return "unknown"


def _text(rec, field, pattern, what):
    value = rec.get(field)
    if not (isinstance(value, str) and pattern.fullmatch(value)) or CONTROL.search(value):
        raise DeliveryLogError(field, f"{value!r} is not {what}")
    return value


def _number(rec, field):
    value = rec.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise DeliveryLogError(field, f"{value!r} is not a PR number of 1 or more")


def _moment(rec, field):
    value = _text(rec, field, ISO, "an ISO-8601 time with a zone")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise DeliveryLogError(field, f"{value!r} is not a real time") from None


def validate_record(rec):
    """Raise DeliveryLogError for anything section 5 does not allow."""
    if not isinstance(rec, dict):
        raise DeliveryLogError("record", "must be a JSON object")
    kind = rec.get("kind")
    if kind not in KINDS:
        raise DeliveryLogError("kind", f"{kind!r} is not one of {', '.join(KINDS)}")
    allowed = MERGED_FIELDS if kind == "merged" else ESCAPE_FIELDS
    extra = sorted(set(rec) - set(allowed))
    if extra:
        raise DeliveryLogError(extra[0], f"not a field of a {kind} record")
    required = MERGED_FIELDS if kind == "merged" else ESCAPE_REQUIRED
    for field in required:
        if field not in rec:
            raise DeliveryLogError(field, "required")
    _moment(rec, "ts")
    _text(rec, "repo", NAME, "a repository name ([A-Za-z0-9._-], 1-100)")
    _text(rec, "gh_repo", GH_REPO, "owner/name")
    _number(rec, "pr")
    if kind == "merged":
        _text(rec, "head_branch", gate_log.BRANCH, "a branch name or `unknown`")
        _text(rec, "merge_sha", SHA, "a 40-character lowercase hex sha")
        _moment(rec, "opened_at")
        _moment(rec, "merged_at")
        return
    if rec["source"] not in SOURCES:
        raise DeliveryLogError("source", f"{rec['source']!r} is not one of {', '.join(SOURCES)}")
    ref_pattern = {"revert": SHA, "trailer": NUMBER, "jira-bug": JIRA_KEY}[rec["source"]]
    _text(rec, "ref", ref_pattern, f"a valid ref for source {rec['source']}")
    if "fixing_pr" in rec:
        _number(rec, "fixing_pr")
    if "jira" in rec:
        _text(rec, "jira", JIRA_KEY, "a Jira key")
    if "gate" in rec and rec["gate"] not in GATE_IDS:
        raise DeliveryLogError("gate", f"{rec['gate']!r} is not one of {', '.join(GATE_IDS)}")
    if "prod" in rec and rec["prod"] not in PRODS:
        raise DeliveryLogError("prod", f"{rec['prod']!r} is not yes or no")
    if "detected_at" in rec:
        _moment(rec, "detected_at")


def append_record(rec, path):
    validate_record(rec)
    line = (json.dumps(rec, separators=(",", ":")) + "\n").encode()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    # One write() on an O_APPEND descriptor: concurrent scans cannot interleave inside a line.
    # O_NOFOLLOW refuses a symlink planted at the log's path.
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if os.write(fd, line) != len(line):
            raise OSError("short write")
    finally:
        os.close(fd)


def _load(path):
    """([valid records in file order], number of lines that are not valid records)."""
    records, bad = [], 0
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return [], 0
    for line in lines:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            validate_record(rec)
        except (ValueError, RecursionError, DeliveryLogError):
            bad += 1
        else:
            records.append(rec)
    return records, bad


def identity_key(rec, ignore=("ts",)):
    """A record reduced to the fields that make it the same fact as another."""
    return json.dumps({k: v for k, v in rec.items() if k not in ignore}, sort_keys=True)


def fact_key(rec):
    """What a record is about: (gh_repo, pr) for a merge, the four escape key fields otherwise."""
    if rec["kind"] == "merged":
        return ("merged", rec["gh_repo"], rec["pr"])
    return ("escape",) + tuple(rec[f] for f in ESCAPE_KEY)


def latest_identities(path, ignore=("ts",)):
    """{fact key: identity key of its latest record}, read once. Latest by `ts`, a later line
    winning a tie, as `read_records` resolves it."""
    latest = {}
    for rec in _load(path)[0]:
        key = fact_key(rec)
        if key not in latest or _moment_of(rec) >= latest[key][0]:
            latest[key] = (_moment_of(rec), identity_key(rec, ignore))
    return {key: ident for key, (_, ident) in latest.items()}


def has_identical(rec, path, ignore=("ts",)):
    """True when the latest record of this fact is the same in every field but those in
    `ignore`. An older identical one does not count: writing again restores it as the latest."""
    return latest_identities(path, ignore).get(fact_key(rec)) == identity_key(rec, ignore)


def read_records(path):
    """(records, unparseable). One record per fact: the first `merged` per (gh_repo, pr), the
    latest `ts` per escape key (a later line wins a tie). A missing log is no records."""
    records, bad = _load(path)
    merged, escapes = {}, {}
    for rec in records:
        if rec["kind"] == "merged":
            merged.setdefault((rec["gh_repo"], rec["pr"]), rec)
        else:
            key = tuple(rec[f] for f in ESCAPE_KEY)
            old = escapes.get(key)
            if old is None or _moment_of(rec) >= _moment_of(old):
                escapes[key] = rec
    return list(merged.values()) + list(escapes.values()), bad


def _moment_of(rec):
    return datetime.fromisoformat(rec["ts"].replace("Z", "+00:00")).astimezone(timezone.utc)
