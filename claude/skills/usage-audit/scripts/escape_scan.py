#!/usr/bin/env python3
"""escape-scan: fill the delivery log (docs/design/2026-12-escape-ledger.md).

    escape-scan scan <repo-path> [--days N]       merged PRs, reverts and `Escapes:` trailers
    escape-scan add --repo-path <p> --site <host> --pr <n> --ref <KEY> [--gate <id>] [--prod yes|no]
                                                  one escape filed from a Jira Bug

`scan` reads merged PRs through `gh` and reverts through `git`, then appends `merged` and
`escape` records to ~/.claude/delivery-log.jsonl (delivery_log.py defines them). It writes only
after every `gh` and `git` call has succeeded, so a failed scan leaves the log untouched. `add`
runs read-only git plumbing and never calls `gh` or the network.

Every value reaches `gh` and `git` as one argument of an argument list, validated first; nothing
goes through a shell. No text from a PR, a commit or a ticket is stored: only ids, numbers, shas,
gate ids and times. Counters of what was skipped go to stderr as one summary line: that is this
tool's whole observability.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "jira-backlog"))

import delivery_log  # noqa: E402
import gate_log  # noqa: E402
import own_site  # noqa: E402

DEFAULT_DAYS, MAX_DAYS = 90, 365
PR_LIMIT = 1000
TRAILER_CAP = 10
TIMEOUT = 120
TRUSTED_FILE = "~/.config/ai-workflow/trusted-commenters"

TRAILER = re.compile(r"Escapes: #(\S+)(?: gate=(\S+))?(?: prod=(\S+))?(?: jira=(\S+))?")
REVERT = re.compile(r"^This reverts commit ([0-9a-f]{40})", re.MULTILINE)
REMOTE = re.compile(r"(?:https?://[^/]+/|ssh://[^/]+/|[^@/\s]+@[^:/\s]+:)([^/\s]+/[^/\s]+?)(?:\.git)?/?")
DAYS = re.compile(r"[0-9]{1,4}")


class ScanError(Exception):
    """A failure of the environment (gh, git, the disk): exit 1."""


class UsageError(Exception):
    """A value that must not reach gh, git or the log: exit 2, one line naming the field."""

    def __init__(self, field, message):
        super().__init__(f"invalid {field}: {message}")


# --- running gh and git -------------------------------------------------------------
def _run(argv, cwd, what):
    try:
        out = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT)
    except FileNotFoundError:
        raise ScanError(f"{argv[0]} not found on PATH") from None
    except subprocess.TimeoutExpired:
        raise ScanError(f"{what} timed out after {TIMEOUT}s") from None
    except OSError as exc:
        raise ScanError(f"{what} could not run: {exc.strerror}") from None
    if out.returncode != 0:
        # The tool's own stderr is not relayed: it can carry text from the remote.
        raise ScanError(f"{what} failed (exit {out.returncode})")
    return out.stdout


def _git(cwd, *args, what=None):
    return _run(gate_log.GIT_SAFE + list(args), cwd, what or f"git {args[0]}")


def _check_dir(path, field):
    if not os.path.isdir(path):
        raise UsageError(field, f"{path!r} is not a directory")


def repo_name(cwd):
    """Basename of the main checkout, so every worktree of one repo reports as one repo."""
    try:
        common = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    except ScanError:
        raise UsageError("repo", f"{cwd!r} is not inside a git repository") from None
    name = os.path.basename(os.path.dirname(common))
    if not delivery_log.NAME.fullmatch(name):
        raise UsageError("repo", f"{name!r} is not a repository name")
    return name


def _moment(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# --- scan -----------------------------------------------------------------------------
def trusted_logins(gh_user):
    trusted = {gh_user}
    try:
        with open(os.path.expanduser(TRUSTED_FILE), encoding="utf-8") as fh:
            for line in fh:
                login = line.split("#", 1)[0].strip()
                if login:
                    trusted.add(login)
    except OSError:
        pass
    return trusted


def parse_trailers(body):
    """([(escaped pr, fields)], bad): every line starting `Escapes:`, the first ten checked."""
    found, bad = [], 0
    attempts = [l for l in (body or "").splitlines() if l.startswith("Escapes:")]
    bad += max(0, len(attempts) - TRAILER_CAP)
    for line in attempts[:TRAILER_CAP]:
        m = TRAILER.fullmatch(line)
        if not m or not delivery_log.NUMBER.fullmatch(m.group(1)):
            bad += 1
            continue
        pr, gate, prod, jira = int(m.group(1)), m.group(2), m.group(3), m.group(4)
        if ((gate and gate not in delivery_log.GATE_IDS) or (prod and prod not in delivery_log.PRODS)
                or (jira and not delivery_log.JIRA_KEY.fullmatch(jira))):
            bad += 1
            continue
        fields = {k: v for k, v in (("gate", gate), ("prod", prod), ("jira", jira)) if v}
        found.append((pr, fields))
    return found, bad


def read_reverts(out):
    """[(revert sha, committed at, body)] from `git log -z --format=%H%x00%cI%x00%B`."""
    parts = out.split("\0")
    return [(parts[i].strip(), parts[i + 1].strip(), parts[i + 2])
            for i in range(0, len(parts) - 2, 3)]


def scan(repo_path, days):
    _check_dir(repo_path, "repo-path")
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    repo = repo_name(repo_path)

    view = json.loads(_run(["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef"],
                           repo_path, "gh repo view") or "null")
    try:
        gh_repo, default = view["nameWithOwner"], view["defaultBranchRef"]["name"]
    except (KeyError, TypeError):
        raise ScanError("gh repo view returned no name or default branch") from None
    if not (isinstance(gh_repo, str) and delivery_log.GH_REPO.fullmatch(gh_repo)):
        raise ScanError("gh repo view returned an invalid repository name")
    if not (isinstance(default, str) and gate_log.BRANCH.fullmatch(default)):
        raise ScanError("gh repo view returned an invalid default branch name")
    try:
        origin = gh_repo_of(repo_path)
    except UsageError:
        raise ScanError("the repo has no usable remote `origin`") from None
    if origin.lower() != gh_repo.lower():
        # gh resolved another repository (a fork's upstream, a renamed remote): its PRs would be
        # filed under the wrong repo.
        raise ScanError(f"origin is {origin}, gh resolves {gh_repo}: run gh repo set-default")
    login = _run(["gh", "api", "user", "--jq", ".login"], repo_path, "gh api user").strip()
    if not login or delivery_log.CONTROL.search(login):
        raise ScanError("gh api user returned no login")
    trusted = trusted_logins(login)

    prs = json.loads(_run(
        ["gh", "pr", "list", "--state", "merged", "--search",
         f"merged:>={cutoff.strftime('%Y-%m-%d')}", "--limit", str(PR_LIMIT), "--json",
         "number,author,headRefName,isCrossRepository,mergeCommit,createdAt,mergedAt,body"],
        repo_path, "gh pr list") or "null")
    if not isinstance(prs, list):
        raise ScanError("gh pr list returned an unexpected shape")
    if len(prs) >= PR_LIMIT:
        raise ScanError(f"gh pr list returned {PR_LIMIT} PRs, so some may be missing: narrow --days")

    _git(repo_path, "fetch", "--quiet", "origin", "--", default)
    since = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
    # --first-parent: the default branch's own line. Commits inside a squash- or merge-commit PR
    # are not walked; a rebase-merged PR's earlier commits are, and pass as direct pushes (a
    # deferred residual, spec D8).
    reverts = read_reverts(_git(repo_path, "log", "-z", "--first-parent",
                                "--format=%H%x00%cI%x00%B",
                                f"--since={since}", f"origin/{default}", "--", what="git log"))

    count = dict(skipped_untrusted=0, bad_trailer=0, orphan_revert=0, revert_of_revert=0,
                 branch_unknown=0, malformed=0)
    stamp = now.isoformat(timespec="seconds")
    base = {"repo": repo, "gh_repo": gh_repo}
    records, in_window = [], {}     # in_window: merge sha -> (pr number, author trusted)

    def emit(rec):
        try:
            delivery_log.validate_record(rec)
        except delivery_log.DeliveryLogError:
            count["malformed"] += 1
        else:
            records.append(rec)

    for p in prs:
        try:
            number, sha = p["number"], p["mergeCommit"]["oid"]
            merged_at, opened_at = p["mergedAt"], p["createdAt"]
            author = p["author"]["login"]
            if _moment(merged_at) < cutoff:
                continue
            branch = "unknown" if p.get("isCrossRepository") else \
                delivery_log.branch_or_unknown(p.get("headRefName"))
            body = p.get("body") if isinstance(p.get("body"), str) else ""
        except (KeyError, TypeError, ValueError, AttributeError):
            count["malformed"] += 1
            continue
        is_trusted = author in trusted
        if branch == "unknown":
            count["branch_unknown"] += 1
        in_window[sha] = (number, is_trusted)
        emit({"ts": stamp, "kind": "merged", **base, "pr": number, "head_branch": branch,
              "merge_sha": sha, "opened_at": opened_at, "merged_at": merged_at})
        trailers, bad = parse_trailers(body)
        count["bad_trailer"] += bad
        if not is_trusted:
            count["skipped_untrusted"] += len(trailers)
            continue
        for escaped, fields in trailers:
            emit({"ts": stamp, "kind": "escape", **base, "pr": escaped, "source": "trailer",
                  "ref": str(number), "fixing_pr": number, **fields, "detected_at": merged_at})

    # A PR merged before the window is known from the log, so its later revert is still seen.
    logged = {r["merge_sha"]: (r["pr"], True) for r in delivery_log.read_records(
        delivery_log.log_path())[0] if r["kind"] == "merged" and r["gh_repo"].lower() == gh_repo.lower()}
    bodies = {sha: body for sha, _, body in reverts}
    logged_reverts = {r["ref"] for r in delivery_log.read_records(delivery_log.log_path())[0]
                      if r["kind"] == "escape" and r["source"] == "revert"
                      and r["gh_repo"].lower() == gh_repo.lower()}
    for sha, committed, body in reverts:
        for reverted in dict.fromkeys(REVERT.findall(body)):
            if REVERT.search(bodies.get(reverted, "")) or reverted in logged_reverts:
                count["revert_of_revert"] += 1      # undoing a revert re-applies the change
                continue
            hit = in_window.get(reverted) or logged.get(reverted)
            if hit is None:
                count["orphan_revert"] += 1
                continue
            rec = {"ts": stamp, "kind": "escape", **base, "pr": hit[0], "source": "revert",
                   "ref": sha, "detected_at": committed}
            via = in_window.get(sha)    # the revert itself came through a PR
            if via is not None:
                if not via[1]:
                    count["skipped_untrusted"] += 1
                    continue
                rec["fixing_pr"] = via[0]
            emit(rec)

    latest = delivery_log.latest_identities(delivery_log.log_path())
    written = {"merged": 0, "escape": 0}
    for rec in records:
        key, identity = delivery_log.fact_key(rec), delivery_log.identity_key(rec)
        if latest.get(key) == identity:
            continue        # already the latest word on this fact; an older copy does not count
        latest[key] = identity
        delivery_log.append_record(rec, delivery_log.log_path())
        written[rec["kind"]] += 1
    summary = " ".join(f"{k}={v}" for k, v in {**{"wrote_merged": written["merged"],
                                                 "wrote_escape": written["escape"]}, **count}.items())
    print(f"escape-scan: {summary}", file=sys.stderr)


# --- add ------------------------------------------------------------------------------
def gh_repo_of(cwd):
    try:
        url = _git(cwd, "config", "--get", "remote.origin.url").strip()
    except ScanError:
        url = ""
    m = REMOTE.fullmatch(url)
    if not m or not delivery_log.GH_REPO.fullmatch(m.group(1)):
        raise UsageError("gh_repo", "the repo has no usable remote `origin`")
    return m.group(1)


def add(args):
    if not delivery_log.NUMBER.fullmatch(args.pr):
        raise UsageError("pr", f"{args.pr!r} is not a PR number")
    if not delivery_log.JIRA_KEY.fullmatch(args.ref):
        raise UsageError("ref", f"{args.ref!r} is not a Jira key such as ABC-123")
    if args.gate is not None and args.gate not in delivery_log.GATE_IDS:
        raise UsageError("gate", f"{args.gate!r} is not one of {', '.join(delivery_log.GATE_IDS)}")
    if args.prod is not None and args.prod not in delivery_log.PRODS:
        raise UsageError("prod", f"{args.prod!r} is not yes or no")
    if not own_site.is_own_site(args.site):
        raise UsageError("site", f"{args.site!r} is not one of your own Jira sites")
    _check_dir(args.repo_path, "repo-path")
    stamp = delivery_log.now_iso()
    rec = {"ts": stamp, "kind": "escape", "repo": repo_name(args.repo_path),
           "gh_repo": gh_repo_of(args.repo_path), "pr": int(args.pr), "source": "jira-bug",
           "ref": args.ref, "jira": args.ref}
    if args.gate:
        rec["gate"] = args.gate
    if args.prod:
        rec["prod"] = args.prod
    rec["detected_at"] = stamp
    path = delivery_log.log_path()
    # detected_at is "now", so it cannot be part of what makes a repeated call the same.
    if not delivery_log.has_identical(rec, path, ignore=("ts", "detected_at")):
        delivery_log.append_record(rec, path)


def build_parser():
    parser = argparse.ArgumentParser(prog="escape-scan", allow_abbrev=False,
                                     description="Fill the delivery log.")
    sub = parser.add_subparsers(dest="command", required=True)
    sc = sub.add_parser("scan", allow_abbrev=False, help="scan a repo's merged PRs and reverts")
    sc.add_argument("repo_path")
    sc.add_argument("--days", default=str(DEFAULT_DAYS))
    ad = sub.add_parser("add", allow_abbrev=False, help="file one escape from a Jira Bug")
    ad.add_argument("--repo-path", required=True)
    ad.add_argument("--site", required=True)
    ad.add_argument("--pr", required=True)
    ad.add_argument("--ref", required=True)
    ad.add_argument("--gate")
    ad.add_argument("--prod")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.command == "scan":
            if not (DAYS.fullmatch(args.days) and 1 <= int(args.days) <= MAX_DAYS):
                raise UsageError("days", f"{args.days!r} is not a number from 1 to {MAX_DAYS}")
            scan(args.repo_path, int(args.days))
        else:
            add(args)
    except (UsageError, delivery_log.DeliveryLogError) as exc:
        print(f"escape-scan: {exc}", file=sys.stderr)
        return 2
    except ScanError as exc:
        print(f"escape-scan: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"escape-scan: cannot complete: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
