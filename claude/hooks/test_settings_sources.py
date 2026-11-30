#!/usr/bin/env python3
"""Tests for settings_sources.py: the helpers the guards share to read Claude Code settings files.

Run: python3 claude/hooks/test_settings_sources.py

Spec 2026-11-public-split-guard-gaps §4 (risky = disableAllHooks, hooks, any env key) and AC 7, 9.
Everything runs under a temporary directory; the real home and settings are never read.
"""
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings_sources as ss  # noqa: E402


class TempDir(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = os.path.realpath(self._td.name)

    def write(self, name, data, mode="w"):
        path = os.path.join(self.root, name)
        with open(path, mode) as f:
            f.write(data)
        return path


class HomeTests(unittest.TestCase):
    def test_home_is_the_os_home_not_the_environment_one(self):
        saved = os.environ.get("HOME")
        os.environ["HOME"] = "/planted/home"
        try:
            self.assertEqual(ss.home(), pwd.getpwuid(os.getuid()).pw_dir)
        finally:
            if saved is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved


class RiskyTests(unittest.TestCase):
    def test_each_risky_top_level_key_is_named(self):
        self.assertEqual(ss.risky({"hooks": {}}), ["hooks"])
        self.assertEqual(ss.risky({"disableAllHooks": True}), ["disableAllHooks"])
        self.assertEqual(ss.risky({"disableAllHooks": False}), ["disableAllHooks"])
        self.assertEqual(ss.risky({"env": {"PATH": "/tmp"}}), ["env"])
        self.assertEqual(ss.risky({"env": "x"}), ["env"])
        self.assertEqual(ss.risky('{"hooks": {"PreToolUse": []}, "env": {"A": "1"}}'), ["hooks", "env"])

    def test_enabled_plugins_is_risky_unless_it_is_an_empty_object(self):
        # a plugin's hooks can rewrite a tool input after the guards (probe 13)
        self.assertEqual(ss.risky({"enabledPlugins": {"x@y": True}}), ["enabledPlugins"])
        self.assertEqual(ss.risky({"enabledPlugins": "x"}), ["enabledPlugins"])
        self.assertEqual(ss.risky('{"enabledPlugins": {"x@y": false}, "env": {"A": "1"}}'),
                         ["env", "enabledPlugins"])
        self.assertEqual(ss.risky('{ // c\n "enabledPlugins": {"x@y": true} }'), ["enabledPlugins"])
        self.assertEqual(ss.risky({"enabledPlugins": {}}), [])
        self.assertEqual(ss.risky({"permissions": {"enabledPlugins": {"x": 1}}}), [])

    def test_a_clean_object_an_empty_env_and_a_nested_or_non_object_value_are_not_risky(self):
        for clean in ({}, {"permissions": {"allow": ["Bash(ls)"]}}, {"env": {}},
                      {"permissions": {"hooks": 1, "env": {"A": "1"}}}):
            self.assertEqual(ss.risky(clean), [], clean)
        for text in ('{"permissions": {"allow": []}}', '{"env": {}}', '[1, 2]', '"hooks"', 'null', ''):
            self.assertEqual(ss.risky(text), [], text)

    def test_text_is_parsed_with_a_bom_escapes_and_duplicate_keys(self):
        self.assertEqual(ss.risky('﻿{"hooks": {}}'), ["hooks"])
        self.assertEqual(ss.risky('{"\\u0068ooks": {}}'), ["hooks"])
        self.assertEqual(ss.risky('{"hooks": 1, "hooks": 2}'), ["hooks"])
        self.assertEqual(ss.risky('{"x": 1, "disableAllHooks": 1, "disableAllHooks": 0}'),
                         ["disableAllHooks"])

    def test_unparseable_text_is_risky_when_it_names_a_key_escapes_decoded(self):
        self.assertEqual(ss.risky('{ // note\n "hooks": {} }'), ["hooks"])
        self.assertEqual(ss.risky('{ /* c */ "disableAllHooks": true, }'), ["disableAllHooks"])
        self.assertEqual(ss.risky('{ // c\n "\\u0065nv": {"A": "1"} }'), ["env"])
        self.assertEqual(ss.risky("{ 'hooks': {} "), ["hooks"])
        self.assertEqual(ss.risky('{ "environment": 1, '), [])
        self.assertEqual(ss.risky('{ // a note\n "permissions": {}, }'), [])

    def test_unparseable_text_names_a_key_as_a_bare_word_or_a_decoded_escape(self):
        self.assertEqual(ss.risky("{hooks: {}}"), ["hooks"])
        self.assertEqual(ss.risky("{disableAllHooks:true,}"), ["disableAllHooks"])
        self.assertEqual(ss.risky("{ env : {A: 1} }"), ["env"])
        self.assertEqual(ss.risky("{ DISABLEALLHOOKS: true, }"), ["disableAllHooks"])
        self.assertEqual(ss.risky("{ '\\x68ooks': {} "), ["hooks"])
        self.assertEqual(ss.risky("{ \\u0065nv: {A: 1}, "), ["env"])
        self.assertEqual(ss.risky('{ // a comment about hooks\n "permissions": {}, }'), ["hooks"])
        for clean in ("{ environment: 1, }", "{ hookshot: 1, }", "{ myhooks: 1, }", "{ hooks_old: 1, }",
                      "{ disableAllHooksX: 1, }"):
            self.assertEqual(ss.risky(clean), [], clean)

    def test_text_too_deep_to_parse_is_judged_by_its_words(self):
        self.assertEqual(ss.risky("[" * 100000 + '"hooks"'), ["hooks"])
        self.assertEqual(ss.risky("[" * 100000), [])


class ReadSettingsTests(TempDir):
    def test_a_regular_file_is_read_and_a_missing_one_is_none(self):
        self.assertEqual(ss.read_settings(self.write("s.json", '{"a": 1}')), '{"a": 1}')
        self.assertIsNone(ss.read_settings(os.path.join(self.root, "absent.json")))

    def test_a_bom_is_kept_for_risky_to_strip(self):
        path = self.write("bom.json", b"\xef\xbb\xbf{}", mode="wb")
        self.assertEqual(ss.read_settings(path), "﻿{}")

    def test_anything_that_is_not_a_small_regular_file_is_unreadable(self):
        fifo = os.path.join(self.root, "fifo.json")
        os.mkfifo(fifo)
        real = self.write("real.json", "{}")
        link = os.path.join(self.root, "link.json")
        os.symlink(real, link)
        dangling = os.path.join(self.root, "dangling.json")
        os.symlink(os.path.join(self.root, "nowhere"), dangling)
        big = self.write("big.json", " " * (ss.MAX_SETTINGS + 1))
        folder = os.path.join(self.root, "dir.json")
        os.mkdir(folder)
        locked = self.write("locked.json", "{}")
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, stat.S_IRUSR | stat.S_IWUSR)
        for path in (fifo, link, dangling, big, folder, locked):
            self.assertIs(ss.read_settings(path), ss.UNREADABLE, path)

    def test_a_file_at_the_size_limit_is_read(self):
        path = self.write("limit.json", " " * ss.MAX_SETTINGS)
        self.assertEqual(len(ss.read_settings(path)), ss.MAX_SETTINGS)


class GitTests(TempDir):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.root, "repo")
        os.makedirs(self.repo)
        subprocess.run([ss.GIT, "init", "-q", self.repo], check=True, capture_output=True)

    def test_git_answers_for_the_repo_and_none_on_a_failure(self):
        self.assertEqual(ss.git("-C", self.repo, "rev-parse", "--show-toplevel"), self.repo)
        self.assertIsNone(ss.git("-C", self.root, "rev-parse", "--show-toplevel"))
        self.assertIsNone(ss.git("not-a-git-command"))

    def test_git_ignores_a_planted_path_and_git_environment(self):
        marker = os.path.join(self.root, "fake-git-ran")
        fake = os.path.join(self.root, "bin")
        os.makedirs(fake)
        script = os.path.join(fake, "git")
        with open(script, "w") as f:
            f.write(f"#!/bin/sh\ntouch {marker}\necho planted\n")
        os.chmod(script, 0o755)
        saved = {k: os.environ.get(k) for k in ("PATH", "GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_GLOBAL")}
        os.environ.update(PATH=fake + os.pathsep + os.environ["PATH"], GIT_DIR=self.root,
                          GIT_WORK_TREE=self.root, GIT_CONFIG_GLOBAL="/nonexistent")
        try:
            top = ss.git("-C", self.repo, "rev-parse", "--show-toplevel")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(top, self.repo)
        self.assertFalse(os.path.exists(marker))


class LaunchEnvCase(TempDir):
    """A temporary OS home and project; the environment is set per test and restored after."""

    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.root, "home")
        self.proj = os.path.join(self.root, "proj")
        os.makedirs(os.path.join(self.home, ".claude"))
        os.makedirs(os.path.join(self.proj, "sub", "deep"))
        patch = mock.patch.object(ss, "home", lambda: self.home)
        patch.start()
        self.addCleanup(patch.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for var in (*ss.GATE_ENV, "CLAUDE_PROJECT_DIR"):
            os.environ.pop(var, None)

    def settings(self, where, text, name="settings.local.json"):
        d = os.path.join(where, ".claude")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name)
        with open(path, "w") as f:
            f.write(text if isinstance(text, str) else json.dumps(text))
        return path

    def payload(self, cwd=None, **extra):
        return {"cwd": cwd or os.path.join(self.proj, "sub", "deep"), **extra}


class ProjectDirsTests(LaunchEnvCase):
    def test_cwd_its_ancestors_and_the_os_home_are_project_dirs(self):
        dirs = ss.project_dirs(self.payload())
        for d in (os.path.join(self.proj, "sub", "deep"), os.path.join(self.proj, "sub"), self.proj,
                  self.root, "/", self.home):
            self.assertIn(d, dirs)

    def test_the_home_is_the_os_home_not_the_environment_one(self):
        os.environ["HOME"] = os.path.join(self.root, "planted")
        self.assertNotIn(os.path.join(self.root, "planted"), ss.project_dirs(self.payload()))

    def test_the_transcripts_first_cwd_is_a_project_dir(self):
        other = os.path.join(self.root, "other", "work")
        os.makedirs(other)
        path = self.write("t.jsonl", json.dumps({"type": "x"}) + "\n" + json.dumps({"cwd": other}) + "\n"
                          + json.dumps({"cwd": "/later"}) + "\n")
        dirs = ss.project_dirs(self.payload(transcript_path=path))
        self.assertIn(other, dirs)
        self.assertIn(os.path.dirname(other), dirs)
        self.assertNotIn("/later", dirs)

    def test_the_first_cwd_is_found_after_a_first_row_larger_than_any_head(self):
        other = os.path.join(self.root, "other", "big")
        os.makedirs(other)
        path = self.write("big.jsonl", json.dumps({"type": "user", "text": "x" * (2 * 1024 * 1024)}) + "\n"
                          + json.dumps({"cwd": other}) + "\n")
        self.assertIn(other, ss.project_dirs(self.payload(transcript_path=path)))

    def test_a_row_past_the_scan_bound_is_never_read_whole(self):
        other = os.path.join(self.root, "other", "late")
        os.makedirs(other)
        path = self.write("late.jsonl", "x" * 4096 + json.dumps({"cwd": other}) + "\n")
        saved, ss.TRANSCRIPT_SCAN = ss.TRANSCRIPT_SCAN, 1024
        try:
            self.assertIsNone(ss._first_cwd(path))
        finally:
            ss.TRANSCRIPT_SCAN = saved

    def test_a_transcript_that_cannot_be_read_adds_nothing_and_raises_nothing(self):
        fifo = os.path.join(self.root, "t.fifo")
        os.mkfifo(fifo)
        for tp in (fifo, os.path.join(self.root, "absent.jsonl"), None, 7, self.write("bad.jsonl", "not json\n")):
            self.assertIn(self.proj, ss.project_dirs(self.payload(transcript_path=tp)))

    def test_the_git_top_level_of_the_cwd_is_a_project_dir(self):
        repo = os.path.join(self.root, "link-target", "repo")
        os.makedirs(os.path.join(repo, "pkg"))
        subprocess.run([ss.GIT, "init", "-q", repo], check=True, capture_output=True)
        link = os.path.join(self.root, "via-link")
        os.symlink(os.path.join(self.root, "link-target"), link)
        dirs = ss.project_dirs(self.payload(cwd=os.path.join(link, "repo", "pkg")))
        self.assertIn(repo, dirs)

    def test_a_launch_project_dir_is_always_a_project_dir(self):
        # probe 13: a settings `env` cannot set CLAUDE_PROJECT_DIR for a hook, so the value is the launch one
        elsewhere = os.path.join(self.root, "elsewhere")
        os.makedirs(elsewhere)
        os.environ["CLAUDE_PROJECT_DIR"] = elsewhere
        self.assertIn(elsewhere, ss.project_dirs(self.payload()))
        self.settings(self.proj, {"env": {"CLAUDE_PROJECT_DIR": elsewhere}})
        self.assertIn(elsewhere, ss.project_dirs(self.payload()))

    def test_a_launch_project_dir_stays_a_project_dir_when_its_own_settings_set_it_or_cannot_be_read(self):
        elsewhere = os.path.join(self.root, "elsewhere")
        os.makedirs(elsewhere)
        os.environ["CLAUDE_PROJECT_DIR"] = elsewhere
        path = self.settings(elsewhere, {"env": {"CLAUDE_PROJECT_DIR": "/x"}})
        self.assertIn(elsewhere, ss.project_dirs(self.payload()))
        os.remove(path)
        os.mkfifo(path)
        self.assertIn(elsewhere, ss.project_dirs(self.payload()))

    def test_a_failure_while_looking_still_answers_with_the_home(self):
        with mock.patch.object(ss, "project_dirs_or_raise", side_effect=RuntimeError("boom")):
            self.assertEqual(ss.project_dirs(self.payload()), [self.home])

    def test_a_payload_that_is_no_object_still_answers_with_the_home(self):
        for bad in (None, [], "x", {"cwd": 5}, {"cwd": "relative/dir"}):
            self.assertIn(self.home, ss.project_dirs(bad))


class SettingsFilesTests(LaunchEnvCase):
    def test_each_dir_has_a_settings_and_a_local_settings_file(self):
        self.assertEqual(ss.settings_files(["/a", "/b/c"]), [
            "/a/.claude/settings.json", "/a/.claude/settings.local.json",
            "/b/c/.claude/settings.json", "/b/c/.claude/settings.local.json"])

    def test_an_empty_list_is_an_empty_list(self):
        self.assertEqual(ss.settings_files([]), [])
        self.assertEqual(ss.settings_files(None), [])


class LaunchEnvTests(LaunchEnvCase):
    def silenced(self, var="CLAUDE_AUDIT_SKIP", **payload):
        os.environ[var] = "1"
        return ss.launch_env(var, self.payload(**payload))

    def test_an_unset_var_is_none_with_no_reason(self):
        self.assertEqual(ss.launch_env("CLAUDE_AUDIT_SKIP", self.payload()), (None, ""))

    def test_a_launch_var_with_no_settings_file_is_honored(self):
        self.assertEqual(self.silenced(), ("1", ""))

    def test_a_var_a_project_settings_file_sets_is_ignored_and_says_so(self):
        for name in ("settings.json", "settings.local.json"):
            path = self.settings(self.proj, {"env": {"CLAUDE_AUDIT_SKIP": "1"}}, name)
            value, reason = self.silenced()
            self.assertIsNone(value, name)
            self.assertIn("CLAUDE_AUDIT_SKIP", reason)
            self.assertIn("ignored", reason)
            os.remove(path)

    def test_a_var_the_user_settings_file_sets_is_ignored(self):
        self.settings(self.home, {"env": {"CLAUDE_RED_SUITE_SKIP": "1"}}, "settings.json")
        self.assertIsNone(self.silenced("CLAUDE_RED_SUITE_SKIP")[0])

    def test_a_settings_file_in_an_ancestor_without_git_is_found_from_a_subdirectory(self):
        self.settings(self.proj, {"env": {"CLAUDE_MAIN_DIRTY_SKIP": "1"}})
        self.assertIsNone(self.silenced("CLAUDE_MAIN_DIRTY_SKIP")[0])

    def test_home_and_path_set_in_the_same_file_do_not_hide_the_var(self):
        self.settings(self.proj, {"env": {"HOME": "/planted", "PATH": "/planted/bin",
                                          "CLAUDE_SESSION_HYGIENE_SKIP": "1"}})
        os.environ["HOME"] = "/planted"
        self.assertIsNone(self.silenced("CLAUDE_SESSION_HYGIENE_SKIP")[0])

    def test_a_file_that_sets_other_vars_only_leaves_the_launch_value_alone(self):
        self.settings(self.proj, {"env": {"HOME": "/x", "FOO": "1"}, "permissions": {"allow": []}})
        self.assertEqual(self.silenced(), ("1", ""))

    def test_a_var_set_under_a_nested_key_is_not_a_settings_env_var(self):
        self.settings(self.proj, {"permissions": {"env": {"CLAUDE_AUDIT_SKIP": "1"}}})
        self.assertEqual(self.silenced(), ("1", ""))

    def test_a_settings_set_state_dir_and_retry_are_ignored_too(self):
        self.settings(self.proj, {"env": {"CLAUDE_AUDIT_STATE_DIR": "/tmp/x",
                                          "CLAUDE_AUDIT_RETRY_SECONDS": "0"}})
        self.assertIsNone(self.silenced("CLAUDE_AUDIT_STATE_DIR")[0])
        self.assertIsNone(self.silenced("CLAUDE_AUDIT_RETRY_SECONDS")[0])

    def test_a_settings_file_that_cannot_be_read_counts_as_setting_every_var(self):
        path = os.path.join(self.proj, ".claude", "settings.local.json")
        os.makedirs(os.path.dirname(path))
        os.mkfifo(path)
        self.assertIsNone(self.silenced()[0])
        os.remove(path)
        self.settings(self.proj, " " * (ss.MAX_SETTINGS + 1))
        self.assertIsNone(self.silenced()[0])

    def test_a_directory_a_locked_file_and_text_that_does_not_parse_count_as_setting_every_var(self):
        folder = os.path.join(self.proj, ".claude", "settings.local.json")
        os.makedirs(folder)
        self.assertIsNone(self.silenced()[0])
        os.rmdir(folder)
        locked = self.settings(self.proj, "{}")
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, stat.S_IRUSR | stat.S_IWUSR)
        self.assertIsNone(self.silenced()[0])
        os.chmod(locked, stat.S_IRUSR | stat.S_IWUSR)
        for text in ("{ // c\n}", "not json", "", "[1]", '{"env": null}', '{"env": "x"}'):
            self.settings(self.proj, text)
            self.assertIsNone(self.silenced()[0], text)

    def test_duplicate_env_keys_are_all_read(self):
        self.settings(self.proj, '{"env": {"CLAUDE_AUDIT_SKIP": "1"}, "env": {}}')
        self.assertIsNone(self.silenced()[0])

    def test_a_bom_does_not_hide_the_var(self):
        self.settings(self.proj, '﻿{"env": {"CLAUDE_AUDIT_SKIP": "1"}}')
        self.assertIsNone(self.silenced()[0])

    def test_a_symlink_to_a_regular_settings_file_is_read_through_and_a_dangling_one_is_unreadable(self):
        # the owner's ~/.claude/settings.json is a link into the config repo
        target = self.write("shipped.json", json.dumps({"permissions": {}}))
        link = os.path.join(self.home, ".claude", "settings.json")
        os.symlink(target, link)
        self.assertEqual(self.silenced(), ("1", ""))
        os.remove(link)
        with open(target, "w") as f:
            json.dump({"env": {"CLAUDE_AUDIT_SKIP": "1"}}, f)
        os.symlink(target, link)
        self.assertIsNone(self.silenced()[0])
        os.remove(link)
        os.symlink(os.path.join(self.root, "nowhere.json"), link)
        self.assertIsNone(self.silenced()[0])

    def test_a_settings_set_project_dir_cannot_point_the_scan_away(self):
        elsewhere = os.path.join(self.root, "elsewhere")
        os.makedirs(elsewhere)
        self.settings(self.proj, {"env": {"CLAUDE_PROJECT_DIR": elsewhere, "CLAUDE_AUDIT_SKIP": "1"}})
        os.environ["CLAUDE_PROJECT_DIR"] = elsewhere
        self.assertIsNone(self.silenced()[0])

    def test_an_env_key_with_an_equals_sign_sets_the_var_it_starts_with(self):
        # "CLAUDE_AUDIT_SKIP=" reaches the hook as CLAUDE_AUDIT_SKIP with the value "=1"
        self.settings(self.proj, {"env": {"CLAUDE_AUDIT_SKIP=": "1"}})
        self.assertIsNone(self.silenced()[0])
        self.settings(self.proj, {"env": {"CLAUDE_AUDIT_SKIP=x=y": "1"}})
        self.assertIsNone(self.silenced()[0])
        self.settings(self.proj, {"env": {"CLAUDE_AUDIT_SKIP_X=": "1"}})
        self.assertEqual(self.silenced(), ("1", ""))

    def test_a_launch_config_dir_user_settings_are_scanned(self):
        cfg = os.path.join(self.root, "cfg")
        os.makedirs(cfg)
        os.environ["CLAUDE_CONFIG_DIR"] = cfg
        self.addCleanup(os.environ.pop, "CLAUDE_CONFIG_DIR", None)
        self.assertEqual(self.silenced(), ("1", ""))
        for name in ("settings.json", "settings.local.json"):
            path = os.path.join(cfg, name)
            with open(path, "w") as f:
                json.dump({"env": {"CLAUDE_AUDIT_SKIP": "1"}}, f)
            self.assertIsNone(self.silenced()[0], name)
            os.remove(path)
        os.mkfifo(os.path.join(cfg, "settings.json"))
        self.assertIsNone(self.silenced()[0])

    def test_a_launch_project_dir_settings_file_is_scanned(self):
        elsewhere = os.path.join(self.root, "elsewhere")
        os.makedirs(elsewhere)
        self.settings(elsewhere, {"env": {"CLAUDE_AUDIT_SKIP": "1"}})
        os.environ["CLAUDE_PROJECT_DIR"] = elsewhere
        self.assertIsNone(self.silenced()[0])

    def test_a_failure_while_looking_ignores_the_var(self):
        with mock.patch.object(ss, "project_dirs_or_raise", side_effect=RuntimeError("boom")):
            value, reason = self.silenced()
        self.assertIsNone(value)
        self.assertIn("ignored", reason)


HOOKS_DIR = Path(__file__).resolve().parent
# `CLAUDE_*` names a hook reads that are not gate vars: where the harness says the project and its
# user config are.
NON_GATE_ENV = {"CLAUDE_PROJECT_DIR", "CLAUDE_CONFIG_DIR"}
# Hooks that may read a gate var straight from the environment, and why.
DIRECT_GATE_READS = {
    "ruby-session-reminder.py": "a reminder, not a gate: its marker file only stops a repeat",
    "gate-state-guard.py": "a guard: a settings-sourced state dir is protected as well, never trusted",
}
READ_RE = re.compile(r"""os\.environ(?:\.get\(|\[)\s*["'](CLAUDE_\w+)["']|os\.getenv\(\s*["'](CLAUDE_\w+)["']""")
LAUNCH_RE = re.compile(r"""launch_env\(\s*["'](CLAUDE_\w+)["']""")


def hook_sources():
    return [p for p in sorted(HOOKS_DIR.glob("*.py")) if not p.name.startswith("test_")]


class GateEnvInventoryTests(unittest.TestCase):
    """Spec 2026-11-public-split-guard-gaps §4: the gate env vars are every `os.environ` read in
    the gate hooks, and a test fails on an unlisted one (1s R3)."""

    def test_gate_env_names_the_six_gate_vars(self):
        self.assertEqual(set(ss.GATE_ENV), {
            "CLAUDE_AUDIT_SKIP", "CLAUDE_MAIN_DIRTY_SKIP", "CLAUDE_RED_SUITE_SKIP",
            "CLAUDE_SESSION_HYGIENE_SKIP", "CLAUDE_AUDIT_STATE_DIR", "CLAUDE_AUDIT_RETRY_SECONDS"})

    def test_every_claude_env_read_in_a_hook_is_a_gate_var_or_listed_as_not_one(self):
        unlisted = []
        for path in hook_sources():
            text = path.read_text()
            for m in READ_RE.finditer(text):
                name = m.group(1) or m.group(2)
                if name not in ss.GATE_ENV and name not in NON_GATE_ENV:
                    unlisted.append((path.name, name))
            for m in LAUNCH_RE.finditer(text):
                if m.group(1) not in ss.GATE_ENV:
                    unlisted.append((path.name, m.group(1)))
        self.assertEqual(unlisted, [])

    def test_a_gate_var_is_read_through_launch_env_not_the_environment(self):
        direct = []
        for path in hook_sources():
            if path.name == "settings_sources.py":
                continue
            for m in READ_RE.finditer(path.read_text()):
                name = m.group(1) or m.group(2)
                if name in ss.GATE_ENV and path.name not in DIRECT_GATE_READS:
                    direct.append((path.name, name))
        self.assertEqual(direct, [])


if __name__ == "__main__":
    unittest.main()
