#!/usr/bin/env python3
"""Tests for session-name.py.

Run: python3 claude/hooks/test_session_name.py
HOME is a temp dir, so the real colours file and worktrees are never read.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().with_name("session-name.py")


class SessionName(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name).resolve()
        self.repo = self.home / "Projects/shop"
        (self.repo / ".git").mkdir(parents=True)

    def colours(self, text):
        f = self.home / ".config/ai-workflow/project-colors"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)

    def run_hook(self, payload):
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run([sys.executable, str(HOOK)], input=raw, capture_output=True, text=True,
                              timeout=15, env=dict(os.environ, HOME=str(self.home)))

    def title(self, cwd=None, **payload):
        r = self.run_hook({"hook_event_name": "UserPromptSubmit", "cwd": str(cwd or self.repo),
                           **payload})
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        if not r.stdout:
            return None
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "UserPromptSubmit")
        return out["sessionTitle"]

    def transcript(self, *lines):
        f = self.home / "t.jsonl"
        f.write_text("\n".join(lines) + "\n")
        return str(f)

    # --- project -------------------------------------------------------------
    def test_a_worktree_is_named_after_its_repo(self):
        wt = self.home / "worktrees/shop/feat/cart"
        wt.mkdir(parents=True)
        (wt / ".git").write_text("gitdir: elsewhere\n")
        self.assertEqual(self.title(wt, session_title="Cart"), "◽ shop · Cart")

    def test_a_subfolder_is_named_after_its_repo(self):
        sub = self.repo / "web/src"
        sub.mkdir(parents=True)
        self.assertEqual(self.title(sub, session_title="Cart"), "◽ shop · Cart")

    def test_a_worktree_inside_the_repo_is_named_after_the_repo(self):
        wt = self.repo / ".claude/worktrees/x"
        wt.mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: {self.repo}/.git/worktrees/x\n")
        self.assertEqual(self.title(wt, session_title="Cart"), "◽ shop · Cart")

    def test_a_worktree_anywhere_else_is_named_after_its_repo(self):
        sub = self.home / "tmp/shop-fix/src"
        sub.mkdir(parents=True)
        (sub.parent / ".git").write_text(f"gitdir: {self.repo}/.git/worktrees/shop-fix\n")
        self.assertEqual(self.title(sub, session_title="Cart"), "◽ shop · Cart")

    def test_a_folder_outside_any_repo_uses_its_own_name(self):
        self.assertEqual(self.title(self.home / "Projects", session_title="Plan"), "◽ Projects · Plan")

    # --- colour --------------------------------------------------------------
    def test_a_listed_project_gets_its_colour(self):
        self.colours("# comment\n\nshop 🟦\n")
        self.assertEqual(self.title(session_title="Cart"), "🟦 shop · Cart")

    def test_an_unlisted_project_shows_its_name_with_a_plain_marker(self):
        self.colours("other 🟦\nmalformed\n")
        self.assertEqual(self.title(session_title="Cart"), "◽ shop · Cart")

    def test_a_colour_added_later_replaces_the_plain_marker(self):
        self.colours("shop 🟦\n")
        self.assertEqual(self.title(session_title="◽ shop · Cart"), "🟦 shop · Cart")

    # --- title ---------------------------------------------------------------
    def test_an_already_prefixed_title_is_left_alone(self):
        self.colours("shop 🟦\n")
        self.assertIsNone(self.title(session_title="🟦 shop · Cart", prompt="go"))

    def test_moving_to_another_project_swaps_the_prefix(self):
        self.colours("shop 🟦\n")
        there = self.title(session_title="◽ Projects · Cart")
        self.assertEqual(there, "🟦 shop · Cart")
        self.assertEqual(self.title(self.home / "Projects", session_title=there), "◽ Projects · Cart")

    def test_a_changed_colour_swaps_the_prefix(self):
        self.colours("shop 🟩\n")
        self.assertEqual(self.title(session_title="🟦 shop · Cart"), "🟩 shop · Cart")

    def test_a_changed_colour_and_a_move_leave_one_prefix(self):
        self.colours("shop 🟩\n")
        self.assertEqual(self.title(self.home / "Projects", session_title="🟦 shop · Cart"),
                         "◽ Projects · Cart")

    def test_a_typed_name_keeps_all_its_words(self):
        for name in ("Audit shop · totals", "shop · totals", "🔥 hot · totals"):
            with self.subTest(name=name):
                self.assertEqual(self.title(session_title=name), "◽ shop · " + name)

    def test_a_prompt_that_says_nothing_waits_for_a_better_name(self):
        for prompt in ("go", "yes please", "/inflight all repos now", "<note>\nThe suite passed with no failures\n</note>"):
            with self.subTest(prompt=prompt):
                self.assertIsNone(self.title(prompt=prompt))

    def test_an_unnamed_session_is_named_after_its_first_prompt(self):
        self.assertEqual(self.title(prompt="\n  Fix the\tcart total  \nmore detail"),
                         "◽ shop · Fix the cart total")

    def test_a_long_prompt_is_cut(self):
        name = self.title(prompt="word " * 40).removeprefix("◽ shop · ")
        self.assertLessEqual(len(name), 50)
        self.assertTrue(name.endswith("…"))

    def test_an_open_session_keeps_its_generated_title(self):
        t = self.transcript('{"type":"ai-title","aiTitle":"Old"}', '{"type":"user"}', "not json",
                            '{"type":"ai-title","aiTitle":"Cart totals"}')
        self.assertEqual(self.title(prompt="go", transcript_path=t), "◽ shop · Cart totals")

    def test_the_words_ai_title_in_a_message_are_not_a_title(self):
        t = self.transcript('{"type":"user","message":"say \\"ai-title\\"","aiTitle":"Wrong"}')
        self.assertEqual(self.title(prompt="Fix the cart", transcript_path=t), "◽ shop · Fix the cart")

    # --- never blocks --------------------------------------------------------
    def test_bad_input_never_blocks(self):
        for raw in ("not json", "[1]", "{}", '{"cwd": 3, "prompt": 4}',
                    json.dumps({"cwd": str(self.repo), "prompt": "x", "transcript_path": "/nope"})):
            with self.subTest(raw=raw):
                r = self.run_hook(raw)
                self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_an_unreadable_colours_file_still_names_the_session(self):
        (self.home / ".config/ai-workflow/project-colors").mkdir(parents=True)
        self.assertEqual(self.title(session_title="Cart"), "◽ shop · Cart")


class Wiring(unittest.TestCase):
    def test_settings_runs_it_on_every_prompt(self):
        settings = json.loads((HOOK.parent.parent / "settings.json").read_text())
        commands = [h["command"] for g in settings["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
        self.assertIn('python3 "$HOME/.claude/hooks/session-name.py"', commands)


if __name__ == "__main__":
    unittest.main()
