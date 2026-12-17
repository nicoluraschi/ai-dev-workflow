#!/usr/bin/env python3
"""Skill-text checks for the escape ledger (spec docs/design/2026-12-escape-ledger.md).

AC18: usage-audit Step 1 names `escape-scan scan`, and area 11 names every field analyze.py
emits in `.delivery[]` and `.escapes_by_gate[]` (taken from a real run, not a hand-kept list).
AC19: each skill that carries an escape convention has exactly one instruction (a paragraph or
bullet, wrapping folded) with the convention's exact form.
"""
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SKILLS = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
import analyze  # noqa: E402

TRAILER = "`Escapes: #<n>[ gate=<id>|none-could][ prod=yes|no][ jira=<KEY>]`"
ESCAPED_FROM = "`Escaped from: <PR url>`"
ADD = ("`escape-scan add --repo-path <checkout> --site <site> --pr <n> --ref <KEY>"
       "[ --gate <id>|none-could][ --prod yes|no]`")


def read(*parts):
    with open(os.path.join(SKILLS, *parts)) as fh:
        return fh.read()


def section(text, start, end):
    i = text.index(start)
    j = text.find(end, i + len(start))
    return text[i:] if j < 0 else text[i:j]


def instructions(text):
    """Paragraphs and bullets, each with its line wrapping folded to single spaces."""
    return [" ".join(unit.split()) for unit in re.split(r"\n\s*\n|\n(?=\s*[-*] )", text)]


def named(field, text):
    """The field in code style, bare or as the last part of a path (`.drift.<field>`)."""
    return re.search(rf"`(?:[.\w\[\]]*\.)?{re.escape(field)}`", text) is not None


def emitted_fields():
    """Keys of one `.delivery[]` row and one `.escapes_by_gate[]` entry from a real run."""
    common = {"ts": "2026-12-17T00:00:00+00:00", "repo": "demo-app", "gh_repo": "acme/demo-app"}
    with tempfile.TemporaryDirectory() as td:
        dlog, glog = os.path.join(td, "d.jsonl"), os.path.join(td, "g.jsonl")
        with open(dlog, "w") as fh:
            for rec in (
                {**common, "kind": "merged", "pr": 1, "head_branch": "feat/a",
                 "merge_sha": "a" * 40, "opened_at": "2026-12-10T00:00:00Z",
                 "merged_at": "2026-12-11T00:00:00Z"},
                {**common, "kind": "escape", "pr": 1, "source": "trailer", "ref": "2",
                 "fixing_pr": 2, "gate": "6-review", "prod": "yes"},
            ):
                fh.write(json.dumps(rec) + "\n")
        open(glog, "w").close()
        out = analyze.delivery_scorecard(dlog, glog, {}, days=30,
                                         now=datetime(2026, 12, 17, tzinfo=timezone.utc))
    return set(out["delivery"][0]), set(out["escapes_by_gate"][0])


class UsageAuditText(unittest.TestCase):
    def setUp(self):
        self.text = read("usage-audit", "SKILL.md")

    def area(self):
        return " ".join(section(self.text, "**11. Delivery scorecard**", "## Step 6").split())

    def test_step1_names_the_scan(self):
        self.assertIn("escape-scan scan", section(self.text, "## Step 1", "## Step 2"))

    def test_area11_names_every_emitted_field(self):
        delivery, by_gate = emitted_fields()
        self.assertTrue(delivery and by_gate)
        area = self.area()
        missing = sorted(f for f in delivery | by_gate | {"out_of_cohort",
                                                          "delivery_log_unparseable"}
                         if not named(f, area))
        self.assertEqual(missing, [])

    def test_named_rejects_an_absent_or_partial_field(self):
        self.assertTrue(named("delivery_log_unparseable", "check `.drift.delivery_log_unparseable`"))
        self.assertFalse(named("escapes", "`prod_escapes` only"))
        self.assertFalse(named("usd", "usd without code style"))

    def test_area11_requires_table_list_counts_and_floor(self):
        area = self.area()
        for phrase in ("one row per lane and tier", "on every run", "floor",
                       "under ten merged PRs"):
            self.assertIn(phrase, area)

    def test_schema_documents_the_record(self):
        schema = section(read("usage-audit", "references", "schema.md"),
                         "## The delivery log", "\n## ")
        for phrase in ("`merged`", "`escape`", "basename", TRAILER):
            self.assertIn(phrase, schema)


class ConventionLines(unittest.TestCase):
    def carrying(self, text, form):
        found = [unit for unit in instructions(text) if form in unit]
        self.assertEqual(len(found), 1, f"{form} in {len(found)} instructions")
        return found[0]

    def test_pr_description_carries_the_trailer(self):
        unit = self.carrying(read("feature-workflow", "references", "pr-description.md"),
                             TRAILER)
        self.assertIn("`jira=`", unit)


    def test_jira_backlog_carries_escaped_from_on_own_sites_only(self):
        text = read("jira-backlog", "SKILL.md")
        unit = self.carrying(text, ESCAPED_FROM)
        self.assertIn(unit, instructions(section(text, "## Create", "\n## ")))
        for phrase in ("Bug", "`own`", "own_site.py", ADD):
            self.assertIn(phrase, unit)


if __name__ == "__main__":
    unittest.main()
