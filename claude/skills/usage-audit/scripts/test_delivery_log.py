#!/usr/bin/env python3
"""Tests for delivery_log.py (docs/design/2026-12-escape-ledger.md section 5, AC10, AC11).

Run: python3 claude/skills/usage-audit/scripts/test_delivery_log.py

Every test writes to a temp file; the real ~/.claude/delivery-log.jsonl is never touched.
Repo, branch and Jira names are invented.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import delivery_log  # noqa: E402

SHA = "a" * 40
SHA2 = "b" * 40


def merged(**over):
    rec = {"ts": "2026-12-01T10:00:00+00:00", "kind": "merged", "repo": "demo-app",
           "gh_repo": "acme/demo-app", "pr": 7, "head_branch": "feat/widget",
           "merge_sha": SHA, "opened_at": "2026-11-30T09:00:00Z",
           "merged_at": "2026-12-01T09:30:00Z"}
    rec.update(over)
    return rec


def escape(**over):
    rec = {"ts": "2026-12-02T10:00:00+00:00", "kind": "escape", "repo": "demo-app",
           "gh_repo": "acme/demo-app", "pr": 7, "source": "trailer", "ref": "12",
           "fixing_pr": 12, "gate": "6-review", "prod": "yes",
           "detected_at": "2026-12-02T09:00:00Z"}
    rec.update(over)
    return rec


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = td.name
        self.log = os.path.join(td.name, "delivery-log.jsonl")


class ValidationTests(Base):
    def test_both_kinds_round_trip(self):
        for rec in (merged(), escape(), escape(source="revert", ref=SHA),
                    escape(source="jira-bug", ref="PAY-123", jira="PAY-123", gate="none-could")):
            delivery_log.validate_record(rec)
            delivery_log.append_record(rec, self.log)
        records, bad = delivery_log.read_records(self.log)
        self.assertEqual(bad, 0)
        self.assertEqual(len(records), 4)
        self.assertIn(merged(), records)

    def test_each_pattern_refuses_a_bad_value(self):
        bad = [
            merged(repo="has space"), merged(repo=""), merged(gh_repo="noslash"),
            merged(gh_repo="a/b/c"), merged(pr=0), merged(pr=True), merged(pr="7"),
            merged(head_branch="-x"), merged(head_branch="a b"), merged(merge_sha="abc"),
            merged(merge_sha="A" * 40), merged(opened_at="yesterday"), merged(kind="other"),
            merged(ts="nope"), merged(extra="text"),
            escape(source="svn"), escape(ref="not-a-key", source="jira-bug"),
            escape(ref="abc", source="revert"), escape(ref="x", source="trailer"),
            escape(gate="9-bogus"), escape(prod="maybe"), escape(jira="lower-1"),
            escape(fixing_pr=0), escape(detected_at="soon"), escape(note="free text"),
        ]
        for rec in bad:
            with self.subTest(rec=rec):
                with self.assertRaises(delivery_log.DeliveryLogError):
                    delivery_log.validate_record(rec)

    def test_control_character_refused_in_every_string_field(self):
        for field in ("repo", "gh_repo", "head_branch", "merge_sha", "merged_at", "ts"):
            for ch in ("\n", "\x1b", "\x00"):
                base = merged()
                base[field] = base[field] + ch
                with self.subTest(field=field, ch=repr(ch)):
                    with self.assertRaises(delivery_log.DeliveryLogError):
                        delivery_log.validate_record(base)
        with self.assertRaises(delivery_log.DeliveryLogError):
            delivery_log.validate_record(escape(ref="12\n"))

    def test_error_names_the_field(self):
        with self.assertRaisesRegex(delivery_log.DeliveryLogError, "invalid gate"):
            delivery_log.validate_record(escape(gate="9-bogus"))

    def test_branch_or_unknown(self):
        self.assertEqual(delivery_log.branch_or_unknown("feat/ok"), "feat/ok")
        for value in ("-x", "a b", "", None, "x" * 201, "a\nb", 5):
            self.assertEqual(delivery_log.branch_or_unknown(value), "unknown", repr(value))

    def test_unknown_branch_is_a_valid_stored_value(self):
        delivery_log.validate_record(merged(head_branch="unknown"))

    def test_log_path_env_then_default(self):
        old = os.environ.pop("DELIVERY_LOG", None)
        try:
            self.assertTrue(delivery_log.log_path().endswith("/.claude/delivery-log.jsonl"))
            os.environ["DELIVERY_LOG"] = self.log
            self.assertEqual(delivery_log.log_path(), self.log)
        finally:
            os.environ.pop("DELIVERY_LOG", None)
            if old is not None:
                os.environ["DELIVERY_LOG"] = old


class AppendTests(Base):
    def test_created_0600_and_only_appended(self):
        delivery_log.append_record(merged(), self.log)
        delivery_log.append_record(merged(pr=8), self.log)
        self.assertEqual(stat.S_IMODE(os.stat(self.log).st_mode), 0o600)
        with open(self.log) as fh:
            self.assertEqual(len(fh.read().splitlines()), 2)

    def test_invalid_record_writes_nothing(self):
        with self.assertRaises(delivery_log.DeliveryLogError):
            delivery_log.append_record(merged(pr=0), self.log)
        self.assertFalse(os.path.exists(self.log))

    def test_symlink_at_the_path_is_refused(self):
        target = os.path.join(self.dir, "elsewhere")
        open(target, "w").close()
        os.symlink(target, self.log)
        with self.assertRaises(OSError):
            delivery_log.append_record(merged(), self.log)
        self.assertEqual(os.path.getsize(target), 0)

    def test_twenty_processes_append_intact_lines(self):
        code = ("import sys; sys.path.insert(0, %r); import delivery_log as d; "
                "d.append_record(%r | {'pr': int(sys.argv[1])}, %r)"
                % (HERE, merged(), self.log))
        procs = [subprocess.Popen([sys.executable, "-c", code, str(n + 1)]) for n in range(20)]
        self.assertTrue(all(p.wait() == 0 for p in procs))
        records, bad = delivery_log.read_records(self.log)
        self.assertEqual(bad, 0)
        self.assertEqual(sorted(r["pr"] for r in records), list(range(1, 21)))

    def test_has_identical_ignores_only_ts(self):
        delivery_log.append_record(merged(), self.log)
        self.assertTrue(delivery_log.has_identical(merged(ts="2027-01-01T00:00:00Z"), self.log))
        self.assertFalse(delivery_log.has_identical(merged(pr=9), self.log))
        self.assertFalse(delivery_log.has_identical(merged(), os.path.join(self.dir, "none")))

    def test_has_identical_can_ignore_more_fields(self):
        delivery_log.append_record(escape(), self.log)
        later = escape(ts="2027-01-01T00:00:00Z", detected_at="2027-01-01T00:00:00Z")
        self.assertFalse(delivery_log.has_identical(later, self.log))
        self.assertTrue(delivery_log.has_identical(later, self.log,
                                                   ignore=("ts", "detected_at")))


class LatestIdenticalTests(Base):
    def test_only_the_latest_record_of_a_fact_counts_as_identical(self):
        delivery_log.append_record(escape(gate="5s"), self.log)
        delivery_log.append_record(escape(gate="6-review"), self.log)
        self.assertFalse(delivery_log.has_identical(escape(gate="5s"), self.log))
        self.assertTrue(delivery_log.has_identical(escape(gate="6-review"), self.log))
        self.assertFalse(delivery_log.has_identical(escape(ref="13", fixing_pr=13), self.log))


class ReadTests(Base):
    def write(self, *lines):
        with open(self.log, "w") as fh:
            for line in lines:
                fh.write((line if isinstance(line, str) else json.dumps(line)) + "\n")

    def test_missing_log_is_empty(self):
        self.assertEqual(delivery_log.read_records(self.log), ([], 0))

    def test_invalid_lines_are_counted_not_returned(self):
        self.write("not json", json.dumps(merged(pr=0)), "[1]", "", merged())
        records, bad = delivery_log.read_records(self.log)
        self.assertEqual((len(records), bad), (1, 3))

    def test_latest_escape_per_key_wins(self):
        old = escape(ts="2026-12-02T10:00:00+00:00", gate="2s")
        new = escape(ts="2026-12-03T10:00:00+00:00", gate="6-review")
        self.write(new, old)                       # file order must not decide
        records, _ = delivery_log.read_records(self.log)
        self.assertEqual([r["gate"] for r in records], ["6-review"])

    def test_first_merged_per_key_wins(self):
        first = merged(ts="2026-12-01T10:00:00+00:00", head_branch="feat/first")
        later = merged(ts="2026-12-05T10:00:00+00:00", head_branch="feat/later")
        self.write(first, later)
        records, _ = delivery_log.read_records(self.log)
        self.assertEqual([r["head_branch"] for r in records], ["feat/first"])

    def test_distinct_keys_are_kept(self):
        self.write(merged(), merged(pr=8), merged(gh_repo="acme/other"),
                   escape(), escape(ref="13", fixing_pr=13))
        records, _ = delivery_log.read_records(self.log)
        self.assertEqual(len(records), 5)


if __name__ == "__main__":
    unittest.main()
