#!/usr/bin/env python3
"""Text checks for proposing a missing Verification check at plan time.

The rule lives once, in the verification contract; every place that writes a plan points to it.
"""
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SKILLS = os.path.dirname(HERE)
CONTRACT = "references/verification-contract.md"
RULE = "Proposing a missing check in a plan"
LIMITS = {
    "Ruby on Rails": ("Metrics/CyclomaticComplexity", "rubocop:disable"),
    "Node and TypeScript (Next.js/React web, Node API)": ("`complexity`", "--suppress-rule complexity"),
    "Python": ("C901", "noqa"),
    "Go": ("gocognit", "//nolint:gocognit"),
}
MUTATION = {
    "Ruby on Rails": "mutant",
    "Node and TypeScript (Next.js/React web, Node API)": "@stryker-mutator/core",
    "Python": "mutmut",
    "Go": "gremlins",
}


def read(*parts):
    with open(os.path.join(*parts)) as fh:
        return fh.read()


def fold(text):
    return " ".join(text.split())


def section(text, start, end):
    i = text.index(start)
    j = text.find(end, i + len(start))
    return text[i:] if j < 0 else text[i:j]


def row(text, area):
    return next(line for line in text.splitlines() if line.startswith(f"| {area} |"))


class Contract(unittest.TestCase):
    def setUp(self):
        self.text = read(HERE, CONTRACT)

    def plan_rule(self):
        return fold(section(self.text, f"## {RULE}", "\n## "))

    def gate(self):
        return fold(section(self.text, "## Running the checks at a gate", "\n## "))

    def test_defines_the_four_row_states(self):
        rule = fold(section(self.text, "## The rule", f"\n## {RULE}"))
        for state in ("a command", "`n/a — <reason>`", "`declined — <date>, <why>`",
                      "`gap — <tool>`"):
            self.assertIn(state, rule)

    def test_gate_reports_a_gap_row_without_blocking(self):
        self.assertRegex(self.gate(), r"\*\*Gaps never block\.\*\*[^.]*[^.]*`gap` row")

    def test_plan_proposes_for_a_touched_area_with_no_command(self):
        rule = self.plan_rule()
        self.assertIn("light or Tier A/B plan", rule)
        self.assertIn("no row, a `gap` row not yet approved, or a `TODO`", rule)
        for part in ("tool and version", "what it would catch", "run time", "licence"):
            self.assertIn(part, rule)

    def test_plan_reopens_an_na_row_it_makes_untrue(self):
        self.assertIn("an `n/a` row whose reason this plan makes untrue", self.plan_rule())

    def test_go_alone_neither_adopts_nor_declines(self):
        self.assertIn("`go` alone does neither", self.plan_rule())

    def test_answer_is_recorded_and_not_asked_again(self):
        rule = self.plan_rule()
        self.assertIn("in the same PR", rule)
        self.assertIn("`declined — <date>, <why>`", rule)
        self.assertIn("`gap — <tool>, approved <date>`", rule)
        self.assertIn("never proposed again", rule)

    def test_adoption_does_not_change_a_light_plan_or_repeat_2d(self):
        rule = self.plan_rule()
        self.assertIn("its own PR", rule)
        self.assertIn("a task in the plan, added only on `adopt`", rule)
        self.assertIn("2d", rule)

    def test_an_approved_tool_is_not_forgotten(self):
        rule = self.plan_rule()
        self.assertIn("Approved but not in yet", rule)
        self.assertIn("a light plan names the pending PR in one line", rule)
        self.assertIn("a Tier A/B plan adds the task and lists it in item 4", rule)

    def test_an_untrue_na_row_is_proposed_even_when_2d_needs_none(self):
        self.assertIn("unless it answers `none needed` on an `n/a` row this plan makes untrue",
                      self.plan_rule())

    def test_repo_without_a_table_gets_one_line(self):
        rule = self.plan_rule()
        self.assertIn("No table", rule)
        self.assertIn("adopt-project-layer", rule)

    def test_every_stack_has_a_limit_with_its_exemption(self):
        for stack, words in LIMITS.items():
            cell = row(section(self.text, f"### {stack}\n", "\n### "), "Maintainability")
            for word in words:
                self.assertIn(word, cell, stack)

    def test_limits_apply_to_new_code_only(self):
        self.assertIn("new code only", fold(section(self.text, "## Complexity limits", "\n## ")))

    def test_every_stack_names_a_mutation_tool(self):
        for stack, tool in MUTATION.items():
            cell = row(section(self.text, f"### {stack}\n", "\n### "), "Robustness")
            self.assertIn(tool, cell, stack)

    def test_paid_ruby_tool_is_for_open_source_repos_only(self):
        cell = row(section(self.text, "### Ruby on Rails\n", "\n### "), "Robustness")
        self.assertRegex(cell, r"open-source repo only")

    def test_mutation_testing_never_runs_at_a_gate(self):
        rule = fold(section(self.text, "## Mutation testing", "\n## "))
        for part in ("advisory", "changed files", "never at a gate or on push"):
            self.assertIn(part, rule)
        self.assertIn("`on demand` row is named, not run", self.gate())


class Pointers(unittest.TestCase):
    def test_brief_points_to_the_rule(self):
        brief = section(read(SKILLS, "feature-workflow", "SKILL.md"), "## Approval brief", "\n## ")
        rule = [b for b in re.split(r"\n(?=- )", brief) if RULE in fold(b)]
        self.assertEqual(len(rule), 1)
        self.assertIn(CONTRACT, fold(rule[0]))

    def test_2d_asks_through_the_same_rule(self):
        phase = section(read(SKILLS, "feature-workflow", "SKILL.md"), "## 2d.", "\n## ")
        bullet = [b for b in re.split(r"\n(?=- )", phase) if "Deterministic check to add" in b]
        self.assertEqual(len(bullet), 1)
        text = fold(bullet[0])
        self.assertIn(RULE, text)
        self.assertIn("item 6", text)
        self.assertIn("already approved is a task listed in item 4", text)

    def test_adopted_repos_mark_an_uncovered_area_as_a_gap(self):
        self.assertIn("an area nothing covers is `gap — <tool>`",
                      fold(read(SKILLS, "adopt-project-layer", "SKILL.md")))

    def test_claude_md_points_to_the_rule(self):
        plans = fold(section(read(SKILLS, "..", "CLAUDE.md"), "## Plans must state", "\n## "))
        self.assertIn(RULE, plans)


if __name__ == "__main__":
    unittest.main()
