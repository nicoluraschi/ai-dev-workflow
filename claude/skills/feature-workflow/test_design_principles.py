#!/usr/bin/env python3
"""Text checks for the design checklist and the plan's Approach line.

The checklist is only useful if each item can be answered against a plan, so every item must be a
question followed by the concrete failure it prevents. The Approach line must be required wherever
a plan's format is defined, and the checklist must be named by each step that applies it.
"""
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
CHECKLIST = "references/design-principles.md"
ITEM = re.compile(r"^\*\*[^*]+\.\*\* .+\? \*Otherwise:\* .+\.$")
TOPICS = ("Simplicity", "Structure", "Data and concurrency", "Failure", "Interfaces")


def read(*parts):
    with open(os.path.join(ROOT, *parts)) as fh:
        return fh.read()


def fold(text):
    return " ".join(text.split())


def section(text, start, end):
    i = text.index(start)
    j = text.find(end, i + len(start))
    return text[i:] if j < 0 else text[i:j]


def items(text):
    """Top-level bullets under the topic headings, wrapping folded."""
    body = text[text.index("\n## " + TOPICS[0]):]
    return [fold(b) for b in re.split(r"\n+- |\n+## [^\n]*", body) if b.strip().startswith("**")]


class Checklist(unittest.TestCase):
    def setUp(self):
        self.text = read("claude", "skills", "feature-workflow", CHECKLIST)

    def test_covers_every_topic(self):
        headings = re.findall(r"^## (.+)$", self.text, re.M)
        self.assertEqual([t for t in TOPICS if t not in headings], [])

    def test_each_topic_has_items(self):
        for topic in TOPICS:
            self.assertIn("\n- **", section(self.text, f"\n## {topic}\n", "\n## "), topic)

    def test_every_item_is_a_question_with_its_failure(self):
        found = items(self.text)
        self.assertEqual(len(found), self.text.count("\n- **"))
        self.assertEqual([i for i in found if not ITEM.match(i)], [])

    def test_item_format_rejects_a_slogan(self):
        self.assertIsNone(ITEM.match("**Coupling.** Keep coupling low."))
        self.assertIsNone(ITEM.match("**Coupling.** Is coupling low?"))

    def test_names_the_principles_the_gates_were_missing(self):
        for word in ("coupling", "cohesion", "idempoten", "duplicat"):
            self.assertIn(word, self.text.lower())


class ApproachLine(unittest.TestCase):
    def test_brief_template_has_the_line_and_its_rule(self):
        brief = section(read("claude", "skills", "feature-workflow", "SKILL.md"),
                        "## Approval brief", "\n## ")
        self.assertRegex(brief, r"(?m)^Approach: ")
        rule = [u for u in re.split(r"\n(?=- )", brief) if u.startswith("- **Approach")]
        self.assertEqual(len(rule), 1)
        self.assertIn(CHECKLIST, rule[0])
        self.assertIn("incomplete", rule[0])

    def test_claude_md_requires_it_of_a_light_plan(self):
        plans = fold(section(read("claude", "CLAUDE.md"), "## Plans must state", "\n## "))
        self.assertIn("*Approach*", plans)
        self.assertIn("incomplete", plans)

    def test_plan_phase_applies_the_checklist(self):
        phase = section(read("claude", "skills", "feature-workflow", "SKILL.md"),
                        "## 2. Plan", "\n## ")
        self.assertIn(CHECKLIST, phase)

    def test_codex_plan_review_applies_the_checklist(self):
        self.assertIn("~/.claude/skills/feature-workflow/" + CHECKLIST,
                      read("codex", "prompts", "2b.md"))

    def test_implementer_follows_the_approach_without_stopping_on_small_helpers(self):
        text = fold(read("claude", "agents", "implementer.md"))
        self.assertIn("**Approach**", text)
        self.assertIn("A small private helper, error class or argument is not a `GAP`", text)

    def test_light_plans_get_the_query_cost_question(self):
        text = read("claude", "skills", "feature-workflow", CHECKLIST)
        self.assertIn("- **Query cost.**", section(text, "\n## Data and concurrency\n", "\n## "))
        self.assertIn("Tier A/B only", fold(text[:text.index("\n## Simplicity")]))


if __name__ == "__main__":
    unittest.main()
