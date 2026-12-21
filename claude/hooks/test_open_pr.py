#!/usr/bin/env python3
"""Tests for open-pr.py.

Run: python3 claude/hooks/test_open_pr.py
PATH holds only a fake `open`, which records its arguments, and a fake `gh`, which says the PR is
not a draft: no browser is opened and GitHub is never asked.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().with_name("open-pr.py")
URL = "https://github.com/me/shop/pull/12"


class OpenPr(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.bin = Path(td.name)
        self.log = self.bin / "opened"
        self.fake("open", f'echo "$*" >> "{self.log}"')
        self.fake("gh", "echo false")

    def fake(self, name, body):
        f = self.bin / name
        f.write_text(f"#!/bin/sh\n{body}\n")
        f.chmod(0o755)

    def opened(self, command, stdout=URL + "\n", raw=None):
        payload = raw if raw is not None else json.dumps({
            "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "tool_input": {"command": command}, "tool_response": {"stdout": stdout}})
        r = subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True,
                           text=True, timeout=15, env={"PATH": str(self.bin)})
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_a_created_pr_opens_once(self):
        self.assertEqual(self.opened("gh pr create --title t --body-file b.md"), [URL])

    def test_it_opens_when_the_url_follows_other_output(self):
        self.assertEqual(self.opened("git push && gh pr create --fill", f"pushed\n{URL}\n"), [URL])

    def test_a_draft_is_not_opened(self):
        self.fake("gh", f'[ "$*" = "pr view {URL} --json isDraft --jq .isDraft" ] && echo true')
        self.assertEqual(self.opened("gh pr create --draft --title t"), [])

    def test_it_opens_when_github_cannot_say_if_it_is_a_draft(self):
        self.fake("gh", "echo offline >&2; exit 1")
        self.assertEqual(self.opened("gh pr create --fill"), [URL])

    def test_every_way_to_create_a_pr_counts(self):
        for command in ("gh pr new --fill", "gh -R me/shop pr create --fill",
                        "gh --repo=me/shop pr create", "git push\ngh pr create --fill; ls -d .",
                        "GH_PAGER= gh pr create --body \"$(cat <<'EOF'\nit's \"foo -d\"\nEOF\n)\""):
            with self.subTest(command=command):
                self.log.unlink(missing_ok=True)
                self.assertEqual(self.opened(command), [URL])

    def test_the_new_pr_opens_when_older_ones_are_listed_too(self):
        old = "https://github.com/me/shop/pull/3"
        for out in (f"{old}\n{URL}\n", f"{URL}\n{old}\n"):
            with self.subTest(out=out):
                self.log.unlink(missing_ok=True)
                self.assertEqual(self.opened("gh pr create --fill; gh pr list --json url", out), [URL])

    def test_other_commands_open_nothing(self):
        for command in ("gh pr view 12 --json url", "cat notes.md",
                        'grep -rn "gh pr create" docs; gh pr view 12 --json url'):
            with self.subTest(command=command):
                self.assertEqual(self.opened(command), [])

    def test_only_a_line_that_is_a_github_pr_url_is_opened(self):
        for out in ("", "no url", f"see {URL}", "https://evil.example/me/shop/pull/12",
                    "https://github.com/me/shop/pull/12/files", "file:///etc/hosts"):
            with self.subTest(out=out):
                self.assertEqual(self.opened("gh pr create --fill", out), [])

    def test_a_browser_that_fails_or_is_missing_never_interrupts(self):
        self.fake("open", "echo broken >&2; exit 1")
        self.assertEqual(self.opened("gh pr create --fill"), [])
        (self.bin / "open").unlink()
        self.assertEqual(self.opened("gh pr create --fill"), [])

    def test_bad_input_never_interrupts(self):
        for raw in ("not json", "[1]", "{}", '{"tool_input": {"command": 3}}',
                    json.dumps({"tool_input": {"command": "gh pr create"}, "tool_response": "x"})):
            with self.subTest(raw=raw):
                self.assertEqual(self.opened("", raw=raw), [])


class Wiring(unittest.TestCase):
    def test_settings_runs_it_after_bash(self):
        settings = json.loads((HOOK.parent.parent / "settings.json").read_text())
        commands = [h["command"] for g in settings["hooks"]["PostToolUse"]
                    if g["matcher"] == "Bash" for h in g["hooks"]]
        self.assertIn('python3 "$HOME/.claude/hooks/open-pr.py"', commands)


if __name__ == "__main__":
    unittest.main()
