#!/usr/bin/env python3
"""Text checks for the simplicity review of finished code (gate `6-simplicity`).

The reviewer must stay read-only and capped, each lane that runs it must say when, and the trivial
lane must not. The rule to drop the review must sit where its scorecard row is read.
"""
import re
import unittest

from test_design_principles import fold, read, section

AGENT = "simplicity-reviewer"
GATE = "6-simplicity"


class Reviewer(unittest.TestCase):
    def setUp(self):
        _, self.front, body = read("claude", "agents", AGENT + ".md").split("---\n", 2)
        self.body = fold(body)

    def test_has_only_read_only_tools(self):
        tools = re.search(r"(?m)^tools: (.+)$", self.front).group(1).split(", ")
        self.assertEqual(tools, ["Read", "Grep", "Glob", "Bash"])

    def test_runs_on_opus_with_a_turn_limit(self):
        self.assertRegex(self.front, r"(?m)^model: opus$")
        self.assertRegex(self.front, r"(?m)^maxTurns: \d+$")

    def test_reads_files_the_diff_command_cannot_show(self):
        self.assertIn("`git status --short --untracked-files=all`", self.body)
        self.assertIn("untracked", self.body)

    def test_caps_findings_and_allows_none(self):
        self.assertIn("At most 3 findings", self.body)
        self.assertIn("Simplicity review: no findings", self.body)

    def test_every_finding_has_its_fields(self):
        for field in ("**Location**", "**Simpler alternative**", "**Problem avoided**", "**Size**"):
            self.assertIn(field, self.body)

    def test_simpler_never_means_worse(self):
        for kept in ("behaviour", "acceptance criteria", "error handling", "security",
                     "accessibility"):
            self.assertIn(kept, section(self.body, "## What must stay the same", "## "))

    def test_applies_two_sections_that_exist(self):
        self.assertIn("*Simplicity* and *Structure*", self.body)
        checklist = "claude/skills/feature-workflow/references/design-principles.md"
        self.assertIn(checklist.replace("claude/", "~/.claude/", 1), self.body)
        for heading in ("\n## Simplicity\n", "\n## Structure\n"):
            self.assertIn(heading, read(checklist))


class WhenItRuns(unittest.TestCase):
    def setUp(self):
        self.workflow = read("claude", "skills", "feature-workflow", "SKILL.md")
        self.lane = read("claude", "skills", "trivial-lane-check", "SKILL.md")
        review = section(self.workflow, "## 6. Review", "\n## ")
        self.rule = fold(section(review, "- **Simplicity review", "\n- **"))

    def test_phase_6_owns_the_rule(self):
        for phrase in (AGENT, "in parallel", "Once per unit", "no code", "acceptance criteria",
                       "**Approach**", "never", "separate PR", "`--deferred`", GATE):
            self.assertIn(phrase, self.rule)

    def test_duplicates_count_once(self):
        self.assertIn("counts once, under `6-review`", self.rule)

    def test_gate_id_is_listed(self):
        ids = section(self.workflow, "## Gate scorecard", "\n## ")
        self.assertIn(f"`{GATE}`", ids)

    def test_light_lane_runs_and_records_it(self):
        light = fold(section(self.lane, "## Light lane", "\n## "))
        self.assertIn(AGENT, light)
        self.assertIn("*Simplicity review*", light)
        self.assertIn(f"`{GATE}`", section(self.lane, "## Record the run", "\n## "))

    def test_trivial_lane_does_not(self):
        self.assertNotIn(AGENT, self.lane.replace(section(self.lane, "## Light lane", "\n## "), ""))

    def test_claude_md_names_it_in_the_light_lane(self):
        light = section(read("claude", "CLAUDE.md"), "  - **Light**", "  - **Tier A/B**")
        self.assertIn(AGENT, light)

    def test_drop_rule_is_where_the_scorecard_is_read(self):
        area = fold(section(read("claude", "skills", "usage-audit", "SKILL.md"),
                            "**10. Gate scorecard**", "**11. "))
        rule = section(area, f"`{GATE}`", " - **")
        for phrase in ("40 runs", "1 in 4", "propose", "`runs_with_action`"):
            self.assertIn(phrase, rule)


if __name__ == "__main__":
    unittest.main()
