#!/usr/bin/env python3
"""Tests for escape_scan.py (docs/design/2026-12-escape-ledger.md, AC1-AC9).

Run: python3 claude/skills/usage-audit/scripts/test_escape_scan.py

`scan` runs against stub `gh` and `git` programs on a temp PATH, so nothing touches the network
or a real repository; `add` runs real git on a throwaway repo and a `gh` stub that records any
call. HOME, DELIVERY_LOG and PATH are all temp: the real ~/.claude/delivery-log.jsonl and the
real trusted-commenters file are never read or written. Repo, branch and Jira names are invented.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "escape_scan.py")
sys.path.insert(0, HERE)

GH_STUB = """#!{py}
import json, os, sys
d = os.environ["STUB_DIR"]
cfg = json.load(open(os.path.join(d, "config.json")))
args = sys.argv[1:]
with open(os.path.join(d, "calls.log"), "a") as fh:
    fh.write("gh " + json.dumps(args) + "\\n")
key = " ".join(args[:2])
if key in cfg.get("gh_fail", []):
    sys.stderr.write("gh: boom\\n")
    sys.exit(1)
if key == "repo view":
    print(json.dumps(cfg["repo_view"]))
elif key == "api user":
    print(cfg["login"])
elif key == "pr list":
    print(json.dumps(cfg["prs"]))
else:
    sys.exit(3)
"""

GIT_STUB = """#!{py}
import json, os, sys
d = os.environ["STUB_DIR"]
cfg = json.load(open(os.path.join(d, "config.json")))
args = sys.argv[1:]
while args[:1] == ["-c"]:
    args = args[2:]
with open(os.path.join(d, "calls.log"), "a") as fh:
    fh.write("git " + json.dumps(args) + "\\n")
if args[0] == "rev-parse":
    print(cfg["common_dir"])
elif args[0] == "fetch":
    sys.exit(cfg.get("fetch_rc", 0))
elif args[0] == "config":
    print(cfg.get("origin", "git@github.com:acme/demo-app.git"))
elif args[0] == "log":
    sys.stdout.write(cfg.get("log", ""))
else:
    sys.exit(3)
"""

SHA_A, SHA_B, SHA_C, SHA_R, SHA_X = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40)
NOW = datetime.now(timezone.utc)


def stamp(delta):
    return (NOW - delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def pr(number, sha, author="owner1", branch="feat/widget", ago=timedelta(days=10), body="",
       fork=False):
    return {"number": number, "author": {"login": author}, "headRefName": branch,
            "isCrossRepository": fork, "mergeCommit": {"oid": sha},
            "createdAt": stamp(ago + timedelta(days=1)), "mergedAt": stamp(ago), "body": body}


def commit(sha, body, when="2026-12-02T10:00:00+00:00"):
    return f"{sha}\0{when}\0{body}\n\0"


def counters(stderr):
    line = [l for l in stderr.splitlines() if "skipped_untrusted=" in l][-1]
    return dict(tok.split("=") for tok in line.split() if "=" in tok)


class ScanBase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = td.name
        self.stubs = os.path.join(self.dir, "bin")
        self.work = os.path.join(self.dir, "work")
        self.home = os.path.join(self.dir, "home")
        for d in (self.stubs, self.work, os.path.join(self.home, ".config/ai-workflow")):
            os.makedirs(d)
        self.log = os.path.join(self.dir, "delivery-log.jsonl")
        for name, text in (("gh", GH_STUB), ("git", GIT_STUB)):
            path = os.path.join(self.stubs, name)
            with open(path, "w") as fh:
                fh.write(text.format(py=sys.executable))
            os.chmod(path, 0o755)
        with open(os.path.join(self.home, ".config/ai-workflow/trusted-commenters"), "w") as fh:
            fh.write("# trusted\nfriend1  # a colleague\n\n")
        self.cfg = {"repo_view": {"nameWithOwner": "acme/demo-app",
                                  "defaultBranchRef": {"name": "main"}},
                    "login": "owner1", "prs": [], "common_dir": "/src/demo-app/.git", "log": ""}

    def run_scan(self, *args, path=None, cfg=None):
        with open(os.path.join(self.stubs, "config.json"), "w") as fh:
            json.dump(cfg or self.cfg, fh)
        env = {"PATH": self.stubs if path is None else path, "HOME": self.home,
               "DELIVERY_LOG": self.log, "STUB_DIR": self.stubs}
        return subprocess.run([sys.executable, SCRIPT, "scan", self.work, *args], env=env,
                              capture_output=True, text=True)

    def records(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return [json.loads(l) for l in fh.read().splitlines()]

    def calls(self):
        with open(os.path.join(self.stubs, "calls.log")) as fh:
            return fh.read().splitlines()

    def escapes(self):
        return [r for r in self.records() if r["kind"] == "escape"]


class WindowTests(ScanBase):
    def test_in_window_prs_yield_one_merged_record_each(self):
        self.cfg["prs"] = [pr(1, SHA_A, branch="feat/one", ago=timedelta(days=5)),
                           pr(2, SHA_B, branch="feat/two", ago=timedelta(days=89))]
        r = self.run_scan()
        self.assertEqual(r.returncode, 0, r.stderr)
        recs = self.records()
        self.assertEqual([x["pr"] for x in recs], [1, 2])
        first = recs[0]
        self.assertEqual((first["kind"], first["repo"], first["gh_repo"], first["head_branch"],
                          first["merge_sha"]), ("merged", "demo-app", "acme/demo-app",
                                                "feat/one", SHA_A))
        self.assertEqual(set(first), {"ts", "kind", "repo", "gh_repo", "pr", "head_branch",
                                      "merge_sha", "opened_at", "merged_at"})

    def test_a_pr_merged_a_second_before_the_cutoff_yields_none(self):
        self.cfg["prs"] = [pr(1, SHA_A, ago=timedelta(days=90, seconds=1))]
        r = self.run_scan()
        self.assertEqual((r.returncode, self.records()), (0, []), r.stderr)

    def test_rescan_adds_nothing(self):
        self.cfg["prs"] = [pr(1, SHA_A), pr(2, SHA_B, body="Escapes: #1 gate=6-review")]
        self.run_scan()
        with open(self.log) as fh:
            before = fh.read()
        r = self.run_scan()
        with open(self.log) as fh:
            self.assertEqual((r.returncode, fh.read()), (0, before), r.stderr)

    def test_default_window_is_90_days_and_days_sets_it(self):
        self.run_scan()
        search = [c for c in self.calls() if '"pr", "list"' in c][-1]
        want = (NOW - timedelta(days=90)).strftime("%Y-%m-%d")
        self.assertIn(f"merged:>={want}", search)
        self.run_scan("--days", "30")
        search = [c for c in self.calls() if '"pr", "list"' in c][-1]
        self.assertIn("merged:>=" + (NOW - timedelta(days=30)).strftime("%Y-%m-%d"), search)

    def test_days_out_of_range_exits_2(self):
        for days in ("366", "0", "-1", "abc"):
            r = self.run_scan("--days", days)
            self.assertEqual(r.returncode, 2, days)
            self.assertEqual(self.records(), [])

    def test_fork_pr_and_bad_branch_store_unknown_and_are_counted(self):
        self.cfg["prs"] = [pr(1, SHA_A, fork=True), pr(2, SHA_B, branch="-x"),
                           pr(3, SHA_C, branch="ok/branch")]
        r = self.run_scan()
        self.assertEqual([x["head_branch"] for x in self.records()],
                         ["unknown", "unknown", "ok/branch"])
        self.assertEqual(counters(r.stderr)["branch_unknown"], "2")

    def test_malformed_pr_is_counted_and_skipped(self):
        bad = pr(1, SHA_A)
        bad["mergeCommit"] = None
        self.cfg["prs"] = [bad, pr(2, SHA_B)]
        r = self.run_scan()
        self.assertEqual([x["pr"] for x in self.records()], [2])
        self.assertEqual(counters(r.stderr)["malformed"], "1")


class RevertTests(ScanBase):
    def test_revert_yields_one_escape_whatever_head_is(self):
        self.cfg["prs"] = [pr(1, SHA_A)]
        self.cfg["log"] = commit(SHA_R, f"Revert it\n\nThis reverts commit {SHA_A}.\n")
        r = self.run_scan()
        self.assertEqual(r.returncode, 0, r.stderr)
        (esc,) = self.escapes()
        self.assertEqual((esc["pr"], esc["source"], esc["ref"], esc["detected_at"]),
                         (1, "revert", SHA_R, "2026-12-02T10:00:00+00:00"))
        self.assertNotIn("fixing_pr", esc)
        self.assertTrue(any("origin/main" in c for c in self.calls() if c.startswith("git")))
        self.assertTrue(any('"fetch"' in c for c in self.calls()))
        # Only the default branch's own line: commits inside a merged PR are never walked (5s).
        log = [c for c in self.calls() if c.startswith("git") and '"log"' in c]
        self.assertTrue(log and all('"--first-parent"' in c for c in log), log)

    def test_phrase_mid_line_yields_nothing(self):
        self.cfg["prs"] = [pr(1, SHA_A)]
        self.cfg["log"] = commit(SHA_R, f"Note: it says This reverts commit {SHA_A} here\n")
        r = self.run_scan()
        self.assertEqual((r.returncode, self.escapes()), (0, []))

    def test_orphan_revert_is_counted(self):
        self.cfg["prs"] = [pr(1, SHA_A)]
        self.cfg["log"] = commit(SHA_R, f"This reverts commit {SHA_X}.\n")
        r = self.run_scan()
        self.assertEqual(self.escapes(), [])
        self.assertEqual(counters(r.stderr)["orphan_revert"], "1")

    def test_revert_through_untrusted_pr_is_counted_not_recorded(self):
        self.cfg["prs"] = [pr(1, SHA_A), pr(2, SHA_R, author="stranger1")]
        self.cfg["log"] = commit(SHA_R, f"This reverts commit {SHA_A}.\n")
        r = self.run_scan()
        self.assertEqual(self.escapes(), [])
        self.assertEqual(counters(r.stderr)["skipped_untrusted"], "1")

    def test_revert_through_trusted_pr_sets_fixing_pr(self):
        self.cfg["prs"] = [pr(1, SHA_A), pr(2, SHA_R, author="friend1")]
        self.cfg["log"] = commit(SHA_R, f"This reverts commit {SHA_A}.\n")
        self.run_scan()
        (esc,) = self.escapes()
        self.assertEqual((esc["pr"], esc["fixing_pr"], esc["ref"]), (1, 2, SHA_R))


class RevertResolutionTests(ScanBase):
    def test_revert_of_a_pr_merged_before_the_window_uses_the_log(self):
        old = {"ts": "2026-09-01T00:00:00+00:00", "kind": "merged", "repo": "demo-app",
               "gh_repo": "acme/demo-app", "pr": 5, "head_branch": "feat/old",
               "merge_sha": SHA_X, "opened_at": "2026-09-01T00:00:00Z",
               "merged_at": "2026-09-01T00:00:00Z"}
        with open(self.log, "w") as fh:
            fh.write(json.dumps(old) + "\n")
        self.cfg["log"] = commit(SHA_R, f"This reverts commit {SHA_X}.\n")
        r = self.run_scan()
        self.assertEqual(r.returncode, 0, r.stderr)
        (esc,) = self.escapes()
        self.assertEqual((esc["pr"], esc["source"], esc["ref"]), (5, "revert", SHA_R))
        self.assertEqual(counters(r.stderr)["orphan_revert"], "0")

    def test_logged_sha_of_another_repo_is_not_used(self):
        old = {"ts": "2026-09-01T00:00:00+00:00", "kind": "merged", "repo": "other",
               "gh_repo": "acme/other", "pr": 5, "head_branch": "feat/old",
               "merge_sha": SHA_X, "opened_at": "2026-09-01T00:00:00Z",
               "merged_at": "2026-09-01T00:00:00Z"}
        with open(self.log, "w") as fh:
            fh.write(json.dumps(old) + "\n")
        self.cfg["log"] = commit(SHA_R, f"This reverts commit {SHA_X}.\n")
        r = self.run_scan()
        self.assertEqual(self.escapes(), [])
        self.assertEqual(counters(r.stderr)["orphan_revert"], "1")

    def test_revert_of_a_revert_is_not_an_escape_of_the_revert_pr(self):
        self.cfg["prs"] = [pr(1, SHA_A), pr(2, SHA_R), pr(3, SHA_C)]
        self.cfg["log"] = (commit(SHA_C, f"Revert the revert\n\nThis reverts commit {SHA_R}.\n")
                           + commit(SHA_R, f"Revert it\n\nThis reverts commit {SHA_A}.\n"))
        r = self.run_scan()
        self.assertEqual([(e["pr"], e["ref"]) for e in self.escapes()], [(1, SHA_R)])
        self.assertEqual(counters(r.stderr)["revert_of_revert"], "1")


class LoggedRevertTests(ScanBase):
    def test_reverting_a_revert_logged_by_an_earlier_scan_is_not_an_escape(self):
        def merged(pr_no, sha):
            return {"ts": "2026-09-01T00:00:00+00:00", "kind": "merged", "repo": "demo-app",
                    "gh_repo": "acme/demo-app", "pr": pr_no, "head_branch": "feat/old",
                    "merge_sha": sha, "opened_at": "2026-09-01T00:00:00Z",
                    "merged_at": "2026-09-01T00:00:00Z"}
        earlier = {"ts": "2026-09-02T00:00:00+00:00", "kind": "escape", "repo": "demo-app",
                   "gh_repo": "acme/demo-app", "pr": 1, "source": "revert", "ref": SHA_R,
                   "fixing_pr": 2, "detected_at": "2026-09-02T00:00:00Z"}
        with open(self.log, "w") as fh:
            for rec in (merged(1, SHA_A), merged(2, SHA_R), earlier):
                fh.write(json.dumps(rec) + "\n")
        self.cfg["log"] = commit(SHA_C, f"Revert the revert\n\nThis reverts commit {SHA_R}.\n")
        r = self.run_scan()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.escapes()), 1)
        self.assertEqual(counters(r.stderr)["revert_of_revert"], "1")


class OriginTests(ScanBase):
    def test_origin_differing_from_gh_is_refused_case_insensitively_equal_passes(self):
        self.cfg["prs"] = [pr(1, SHA_A)]
        self.cfg["origin"] = "git@github.com:Acme/Demo-App.git"
        r = self.run_scan()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.cfg["origin"] = "https://github.com/acme/forked-app.git"
        r = self.run_scan()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        self.assertIn("origin is acme/forked-app, gh resolves acme/demo-app", r.stderr)
        self.assertIn("gh repo set-default", r.stderr)

    def test_refused_origin_writes_nothing(self):
        self.cfg["prs"] = [pr(1, SHA_A)]
        self.cfg["origin"] = "https://github.com/acme/forked-app.git"
        self.run_scan()
        self.assertFalse(os.path.exists(self.log))


class TrailerTests(ScanBase):
    def test_trusted_trailer_fields(self):
        self.cfg["prs"] = [pr(20, SHA_B, body="Fix.\n\nEscapes: #12 gate=6-review prod=yes\n")]
        r = self.run_scan()
        self.assertEqual(r.returncode, 0, r.stderr)
        (esc,) = self.escapes()
        self.assertEqual((esc["pr"], esc["source"], esc["ref"], esc["fixing_pr"], esc["gate"],
                          esc["prod"]), (12, "trailer", "20", 20, "6-review", "yes"))
        self.assertNotIn("jira", esc)

    def test_jira_field_and_bare_trailer(self):
        self.cfg["prs"] = [pr(20, SHA_B, body="Escapes: #12 jira=PAY-9\nEscapes: #13\n")]
        self.run_scan()
        by_pr = {e["pr"]: e for e in self.escapes()}
        self.assertEqual(by_pr[12]["jira"], "PAY-9")
        self.assertNotIn("gate", by_pr[13])

    def test_trusted_commenters_file_is_honoured(self):
        self.cfg["prs"] = [pr(20, SHA_B, author="friend1", body="Escapes: #12\n")]
        self.run_scan()
        self.assertEqual(len(self.escapes()), 1)

    def test_bad_trailers_are_ignored_and_counted_siblings_still_count(self):
        body = "\n".join([
            "Escapes: #1 gate=9-bogus", "Escapes: #2 prod=maybe", "Escapes: #abc",
            "Escapes: #4 extra", "Escapes: #5 jira=lower-1", "Escapes: #0",
            "Escapes: #7 gate=2s", "  Escapes: #8", "see Escapes: #9"])
        self.cfg["prs"] = [pr(20, SHA_B, body=body)]
        r = self.run_scan()
        self.assertEqual([e["pr"] for e in self.escapes()], [7])
        self.assertEqual(counters(r.stderr)["bad_trailer"], "6")

    def test_eleventh_trailer_is_ignored_and_counted(self):
        body = "\n".join(f"Escapes: #{n}" for n in range(101, 112))
        self.cfg["prs"] = [pr(20, SHA_B, body=body)]
        r = self.run_scan()
        self.assertEqual([e["pr"] for e in self.escapes()], list(range(101, 111)))
        self.assertEqual(counters(r.stderr)["bad_trailer"], "1")

    def test_untrusted_author_is_skipped_and_counted(self):
        self.cfg["prs"] = [pr(20, SHA_B, author="stranger1", body="Escapes: #12\n")]
        r = self.run_scan()
        self.assertEqual(self.escapes(), [])
        self.assertEqual(counters(r.stderr)["skipped_untrusted"], "1")

    def test_trailer_for_a_pr_with_no_merged_record_is_recorded(self):
        self.cfg["prs"] = [pr(20, SHA_B, body="Escapes: #3\n")]     # PR 3 is not in the window
        self.run_scan()
        self.assertEqual([r["pr"] for r in self.records() if r["kind"] == "escape"], [3])

    def test_edited_trailer_lands_on_the_next_scan(self):
        self.cfg["prs"] = [pr(20, SHA_B, body="Escapes: #3\n")]
        self.run_scan()
        self.cfg["prs"] = [pr(20, SHA_B, body="Escapes: #3 gate=2s\n")]
        self.run_scan()
        self.assertEqual([e.get("gate") for e in self.escapes()], [None, "2s"])

    def test_edit_back_to_an_earlier_value_is_written_again(self):
        for gate in ("5s", "6-review", "5s"):
            self.cfg["prs"] = [pr(20, SHA_B, body=f"Escapes: #3 gate={gate}\n")]
            self.assertEqual(self.run_scan().returncode, 0)
        self.assertEqual([e["gate"] for e in self.escapes()], ["5s", "6-review", "5s"])
        import delivery_log
        (resolved,) = [r for r in delivery_log.read_records(self.log)[0] if r["kind"] == "escape"]
        self.assertEqual(resolved["gate"], "5s")
        self.run_scan()                                   # unchanged: nothing more
        self.assertEqual(len(self.escapes()), 3)


class FailureTests(ScanBase):
    def assert_fails_clean(self, r):
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        self.assertFalse(os.path.exists(self.log))

    def test_gh_missing(self):
        self.cfg["prs"] = [pr(1, SHA_A)]
        os.remove(os.path.join(self.stubs, "gh"))
        self.assert_fails_clean(self.run_scan())

    def test_gh_failing_at_each_call(self):
        for call in ("repo view", "api user", "pr list"):
            with self.subTest(call=call):
                self.cfg["prs"] = [pr(1, SHA_A)]
                self.cfg["gh_fail"] = [call]
                self.assert_fails_clean(self.run_scan())

    def test_fetch_failing_writes_nothing_even_with_prs(self):
        self.cfg["prs"] = [pr(1, SHA_A)]
        self.cfg["fetch_rc"] = 1
        self.assert_fails_clean(self.run_scan())

    def test_invalid_default_branch(self):
        self.cfg["repo_view"]["defaultBranchRef"]["name"] = "-x"
        self.assert_fails_clean(self.run_scan())

    def test_invalid_repo_name(self):
        self.cfg["repo_view"]["nameWithOwner"] = "no-slash"
        self.assert_fails_clean(self.run_scan())

    def test_exactly_1000_prs_fails(self):
        self.cfg["prs"] = [pr(n, f"{n:040x}") for n in range(1, 1001)]
        r = self.run_scan()
        self.assert_fails_clean(r)
        self.assertIn("--days", r.stderr)

    def test_not_a_directory_fails(self):
        with open(os.path.join(self.stubs, "config.json"), "w") as fh:
            json.dump(self.cfg, fh)
        env = {"PATH": self.stubs, "HOME": self.home, "DELIVERY_LOG": self.log,
               "STUB_DIR": self.stubs}
        r = subprocess.run([sys.executable, SCRIPT, "scan", os.path.join(self.dir, "nope")],
                           env=env, capture_output=True, text=True)
        self.assert_fails_clean(r)


class AddTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = td.name
        self.home = os.path.join(self.dir, "home")
        os.makedirs(os.path.join(self.home, ".config/ai-workflow"))
        with open(os.path.join(self.home, ".config/ai-workflow/jira-own-sites"), "w") as fh:
            fh.write("own.example.net  # my site\n")
        self.stubs = os.path.join(self.dir, "bin")
        os.makedirs(self.stubs)
        gh = os.path.join(self.stubs, "gh")
        with open(gh, "w") as fh:
            fh.write(f"#!{sys.executable}\nimport os\n"
                     "open(os.path.join(os.environ['STUB_DIR'], 'gh-called'), 'w').close()\n")
        os.chmod(gh, 0o755)
        self.repo = os.path.join(self.dir, "demo-app")
        os.makedirs(self.repo)
        for args in (["init", "-q"], ["remote", "add", "origin",
                                      "git@github.com:acme/demo-app.git"]):
            subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)
        self.log = os.path.join(self.dir, "delivery-log.jsonl")

    def add(self, **over):
        args = {"--repo-path": self.repo, "--site": "own.example.net", "--pr": "12",
                "--ref": "PAY-123"}
        args.update(over)
        argv = [x for k, v in args.items() if v is not None for x in (k, v)]
        env = dict(os.environ, HOME=self.home, DELIVERY_LOG=self.log, STUB_DIR=self.stubs,
                   PATH=self.stubs + os.pathsep + os.environ["PATH"])
        return subprocess.run([sys.executable, SCRIPT, "add", *argv], env=env,
                              capture_output=True, text=True)

    def records(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return [json.loads(l) for l in fh.read().splitlines()]

    def test_own_site_appends_one_jira_bug_escape(self):
        r = self.add(**{"--gate": "5s", "--prod": "yes"})
        self.assertEqual(r.returncode, 0, r.stderr)
        (rec,) = self.records()
        self.assertEqual((rec["kind"], rec["source"], rec["pr"], rec["ref"], rec["jira"],
                          rec["gate"], rec["prod"], rec["repo"], rec["gh_repo"]),
                         ("escape", "jira-bug", 12, "PAY-123", "PAY-123", "5s", "yes",
                          "demo-app", "acme/demo-app"))
        self.assertIn("detected_at", rec)
        self.assertFalse(os.path.exists(os.path.join(self.stubs, "gh-called")))

    def test_https_remote_is_parsed(self):
        subprocess.run(["git", "remote", "set-url", "origin", "https://github.com/acme/demo-app.git"],
                       cwd=self.repo, check=True, capture_output=True)
        self.assertEqual(self.add().returncode, 0)
        self.assertEqual(self.records()[0]["gh_repo"], "acme/demo-app")

    def test_refusals_exit_2_with_one_line_naming_the_field_and_write_nothing(self):
        cases = [("site", {"--site": "client.example.org"}),
                 ("site", {"--site": "own.example.net.evil.test"}),
                 ("ref", {"--ref": "bad-key"}), ("ref", {"--ref": "PAY-1\n"}),
                 ("pr", {"--pr": "0"}), ("pr", {"--pr": "x"}),
                 ("gate", {"--gate": "9-bogus"}), ("prod", {"--prod": "maybe"})]
        for field, over in cases:
            with self.subTest(over=over):
                r = self.add(**over)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
                self.assertIn(f"invalid {field}", r.stderr)
                self.assertEqual(self.records(), [])
        self.assertFalse(os.path.exists(os.path.join(self.stubs, "gh-called")))

    def test_repo_without_origin_is_refused(self):
        subprocess.run(["git", "remote", "remove", "origin"], cwd=self.repo, check=True,
                       capture_output=True)
        r = self.add()
        self.assertEqual(r.returncode, 2)
        self.assertIn("invalid gh_repo", r.stderr)

    def test_repeat_writes_nothing_changed_prod_writes_one(self):
        self.assertEqual(self.add(**{"--prod": "no"}).returncode, 0)
        self.assertEqual(self.add(**{"--prod": "no"}).returncode, 0)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.add(**{"--prod": "yes"}).returncode, 0)
        self.assertEqual([r["prod"] for r in self.records()], ["no", "yes"])

    def test_changing_back_to_an_earlier_value_is_written_again(self):
        for prod in ("no", "yes", "no"):
            self.assertEqual(self.add(**{"--prod": prod}).returncode, 0)
        self.assertEqual([r["prod"] for r in self.records()], ["no", "yes", "no"])


if __name__ == "__main__":
    unittest.main()
