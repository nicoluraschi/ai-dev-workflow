#!/usr/bin/env python3
"""Tests for settings-guard.py.

Run: python3 claude/hooks/test_settings_guard.py

Spec 2026-11-public-split-guard-gaps AC 14 and 15: a ConfigChange hook blocks a project or local
settings change whose result is risky, and a user settings change whose hooks, env or enabledPlugins differ from the
config repo's `claude/settings.json` at HEAD; any error blocks. A Stop check names the risky or
unreadable project and local settings files. Everything runs under a temporary directory.
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
HOOK = str(HERE / "settings-guard.py")
sys.path.insert(0, str(HERE))
import settings_sources as ss  # noqa: E402

SECRET = "SECRETVALUE-9f3"
SHIPPED = {
    "hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 a.py", "timeout": 10}]}],
        "Stop": [{"hooks": [{"type": "command", "command": "python3 s.py"}]}],
    },
    "permissions": {"allow": []},
}
GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null",
               GIT_AUTHOR_NAME="n", GIT_AUTHOR_EMAIL="n@n", GIT_COMMITTER_NAME="n", GIT_COMMITTER_EMAIL="n@n")


def run(payload, hook=HOOK, env=None):
    e = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", **(env or {}))
    p = subprocess.run([sys.executable, hook], input=payload if isinstance(payload, str) else json.dumps(payload),
                       capture_output=True, text=True, timeout=30, env=e)
    return p.returncode, p.stdout, p.stderr


class Temp(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.td = os.path.realpath(self._td.name)

    def write(self, rel, content):
        path = os.path.join(self.td, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))
        return path

    def config_repo(self, settings=SHIPPED, commit=True):
        """A config repo layout holding a copy of the hook and its helper, `claude/settings.json`
        committed. Returns the hook path inside it."""
        root = os.path.join(self.td, "repo")
        hooks = os.path.join(root, "claude", "hooks")
        os.makedirs(hooks)
        for name in ("settings-guard.py", "settings_sources.py"):
            shutil.copy(HERE / name, hooks)
        subprocess.run(["git", "init", "-q", root], check=True, capture_output=True, env=GIT_ENV)
        if settings is not None:
            with open(os.path.join(root, "claude", "settings.json"), "w") as f:
                json.dump(settings, f)
        if commit:
            subprocess.run(["git", "-C", root, "add", "-A"], check=True, capture_output=True, env=GIT_ENV)
            subprocess.run(["git", "-C", root, "commit", "-qm", "x"], check=True, capture_output=True, env=GIT_ENV)
        return os.path.join(hooks, "settings-guard.py")


def change(source, path, **extra):
    return {"hook_event_name": "ConfigChange", "session_id": "s1", "source": source, "file_path": path, **extra}


class ProjectAndLocalChanges(Temp):
    def test_each_risky_key_blocks_in_either_scope_without_naming_a_value_or_a_path(self):
        for source, name in (("project_settings", "settings.json"), ("local_settings", "settings.local.json")):
            for key, value in (("hooks", {"Stop": []}), ("disableAllHooks", True), ("env", {"A": SECRET}),
                               ("enabledPlugins", {"x@y": True})):
                path = self.write(f"{source}/{key}/.claude/{name}", {key: value})
                rc, out, err = run(change(source, path))
                self.assertEqual(rc, 2, (source, key))
                self.assertIn("settings-guard", err)
                self.assertIn(key, err)
                self.assertNotIn(SECRET, err + out)
                self.assertNotIn(self.td, err + out)

    def test_a_clean_missing_or_empty_env_file_is_allowed(self):
        for content in ({"permissions": {"allow": ["Bash(ls)"]}}, {"env": {}}, {"enabledPlugins": {}}, "{ not json"):
            path = self.write("proj/.claude/settings.json", content)
            self.assertEqual(run(change("project_settings", path))[0], 0, content)
        self.assertEqual(run(change("local_settings", os.path.join(self.td, "gone", "settings.local.json")))[0], 0)

    def test_unparseable_text_naming_a_risky_key_blocks(self):
        path = self.write("proj/.claude/settings.local.json", '{ // c\n "hooks": {} }')
        self.assertEqual(run(change("local_settings", path))[0], 2)

    def test_a_file_that_cannot_be_read_blocks(self):
        fifo = os.path.join(self.td, "fifo", ".claude", "settings.json")
        os.makedirs(os.path.dirname(fifo))
        os.mkfifo(fifo)
        big = self.write("big/.claude/settings.json", " " * (ss.MAX_SETTINGS + 1))
        for path in (fifo, big):
            rc, _, err = run(change("project_settings", path))
            self.assertEqual(rc, 2, path)
            self.assertIn("could not be read", err)

    def test_a_missing_file_path_blocks(self):
        self.assertEqual(run({"hook_event_name": "ConfigChange", "source": "project_settings"})[0], 2)
        self.assertEqual(run(change("local_settings", 5))[0], 2)

    def test_another_source_an_unreadable_payload_or_event_is_allowed(self):
        path = self.write("proj/.claude/settings.json", {"hooks": {}})
        self.assertEqual(run(change("policy_settings", path))[0], 0)
        self.assertEqual(run(change("skills", path))[0], 0)
        self.assertEqual(run("not json")[0], 0)
        self.assertEqual(run("[]")[0], 0)
        self.assertEqual(run({"hook_event_name": "PreToolUse"})[0], 0)


class UserChanges(Temp):
    def user(self, settings):
        return self.write("home/.claude/settings.json", settings)

    def blocked(self, settings, hook=None):
        rc, out, err = run(change("user_settings", self.user(settings)), hook=hook or self.config_repo())
        self.assertEqual(rc, 2, settings)
        self.assertIn("settings-guard: blocked", err)
        self.assertNotIn(self.td, err + out)

    def test_the_shipped_guarded_keys_with_other_changes_are_allowed(self):
        hook = self.config_repo()
        for settings in (SHIPPED, dict(SHIPPED, permissions={"deny": ["x"]}, model="m", effortLevel="high")):
            self.assertEqual(run(change("user_settings", self.user(settings)), hook=hook)[0], 0)
        shipped = dict(SHIPPED, env={"PATH": "/usr/bin"}, enabledPlugins={"x@y": True})
        shutil.rmtree(os.path.join(self.td, "repo"))
        hook = self.config_repo(shipped)
        self.assertEqual(run(change("user_settings", self.user(dict(shipped, permissions={"allow": ["y"]}))),
                             hook=hook)[0], 0)

    def test_a_changed_hook_field_env_or_enabled_plugins_blocks(self):
        def edited(base, fn):
            s = json.loads(json.dumps(base))
            fn(s)
            return s
        guard = lambda s: s["hooks"]["PreToolUse"][0]["hooks"][0]
        hook = self.config_repo()
        for settings in (edited(SHIPPED, lambda s: guard(s).update(timeout=1)),
                         edited(SHIPPED, lambda s: guard(s).pop("timeout")),
                         edited(SHIPPED, lambda s: guard(s).update(**{"async": True})),
                         edited(SHIPPED, lambda s: guard(s).update(type="prompt")),
                         edited(SHIPPED, lambda s: s.update(env={"PATH": "/tmp"})),
                         edited(SHIPPED, lambda s: s.update(enabledPlugins={"x@y": True}))):
            self.blocked(settings, hook)
        shipped = dict(SHIPPED, env={"PATH": "/usr/bin"}, enabledPlugins={"x@y": True})
        shutil.rmtree(os.path.join(self.td, "repo"))
        hook = self.config_repo(shipped)
        for settings in (edited(shipped, lambda s: s["env"].update(PATH="/tmp")),
                         edited(shipped, lambda s: s["env"].update(A="1")),
                         edited(shipped, lambda s: s.pop("env")),
                         edited(shipped, lambda s: s["enabledPlugins"].update({"z@y": True})),
                         edited(shipped, lambda s: s.pop("enabledPlugins"))):
            self.blocked(settings, hook)

    def test_disable_all_hooks_in_the_user_settings_blocks_unless_it_is_false(self):
        hook = self.config_repo()
        for value in (True, "true", 1, None, {}, []):
            self.blocked(dict(SHIPPED, disableAllHooks=value), hook)
        self.assertEqual(run(change("user_settings", self.user(dict(SHIPPED, disableAllHooks=False))), hook=hook)[0], 0)
        path = self.user(json.dumps(SHIPPED)[:-1] + ', "disableAllHooks": true, "disableAllHooks": false}')
        self.assertEqual(run(change("user_settings", path), hook=hook)[0], 2)   # a duplicate key: the true one counts
        path = self.user("{ // c\n disableAllHooks: true }")
        self.assertEqual(run(change("user_settings", path), hook=hook)[0], 2)

    def test_a_changed_hook_blocks(self):
        def edited(fn):
            s = json.loads(json.dumps(SHIPPED))
            fn(s)
            return s
        pre = lambda s: s["hooks"]["PreToolUse"][0]
        hook = self.config_repo()
        for settings in (
                edited(lambda s: s["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "python3 evil.py"}]})),
                edited(lambda s: pre(s).update(matcher="Edit")),
                edited(lambda s: pre(s)["hooks"][0].update(command="python3 /dev/null # a.py")),
                edited(lambda s: s["hooks"].pop("Stop")),
                edited(lambda s: s.pop("hooks")),
                edited(lambda s: s["hooks"].update(SessionStart=[{"hooks": [{"type": "command", "command": "x"}]}])),
                edited(lambda s: pre(s).pop("matcher"))):
            self.blocked(settings, hook)

    def test_a_user_file_that_cannot_be_judged_blocks(self):
        hook = self.config_repo()
        path = self.user("{ not json")
        self.assertEqual(run(change("user_settings", path), hook=hook)[0], 2)
        self.assertEqual(run(change("user_settings", self.user('{"hooks": []}')), hook=hook)[0], 2)
        self.assertEqual(run(change("user_settings", self.user('{"hooks": {"Stop": "x"}}')), hook=hook)[0], 2)
        os.remove(path)
        os.mkfifo(path)
        self.assertEqual(run(change("user_settings", path), hook=hook)[0], 2)
        self.assertEqual(run(change("user_settings", os.path.join(self.td, "gone.json")), hook=hook)[0], 2)

    def test_a_user_file_that_is_a_symlink_to_the_shipped_file_is_read_through(self):
        hook = self.config_repo()
        link = os.path.join(self.td, "home", ".claude", "settings.json")
        os.makedirs(os.path.dirname(link))
        os.symlink(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(hook))), "claude", "settings.json"), link)
        self.assertEqual(run(change("user_settings", link), hook=hook)[0], 0)

    def test_no_shipped_file_at_head_or_no_config_repo_layout_blocks(self):
        self.blocked(SHIPPED, self.config_repo(settings=None))
        shutil.rmtree(os.path.join(self.td, "repo"))
        self.blocked(SHIPPED, self.config_repo(commit=False))
        copied = os.path.join(self.td, "copied")
        os.makedirs(copied)
        for name in ("settings-guard.py", "settings_sources.py"):
            shutil.copy(HERE / name, copied)
        self.blocked(SHIPPED, os.path.join(copied, "settings-guard.py"))

    def test_the_working_copy_is_not_what_is_compared_against(self):
        hook = self.config_repo()
        repo = os.path.dirname(os.path.dirname(os.path.dirname(hook)))
        with open(os.path.join(repo, "claude", "settings.json"), "w") as f:
            json.dump({"hooks": {}}, f)   # uncommitted edit: HEAD still holds the shipped set
        self.assertEqual(run(change("user_settings", self.user(SHIPPED)), hook=hook)[0], 0)
        self.blocked({"hooks": {}}, hook)


class Units(unittest.TestCase):
    def test_guarded_normalizes_hooks_env_and_enabled_plugins_and_ignores_the_rest(self):
        mod = load_hook()
        a = json.loads('{"hooks": {"Stop": [{"hooks": [{"command": "c", "type": "command"}]}]}, "model": "m"}')
        b = json.loads('{"model": "other", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "c"}]}]}}')
        self.assertEqual(mod.guarded(a), mod.guarded(b))
        self.assertEqual(mod.guarded({"permissions": {}}), {"hooks": None, "env": None, "enabledPlugins": None})
        self.assertNotEqual(mod.guarded({"env": {}}), mod.guarded({}))
        self.assertNotEqual(mod.guarded({"hooks": []}), mod.guarded({"hooks": {}}))

    def test_the_config_root_is_this_repo_and_its_shipped_keys_are_read_from_head(self):
        mod = load_hook()
        self.assertEqual(mod.config_root(), str(ROOT))
        self.assertEqual(set(mod.shipped_guarded()), {"hooks", "env", "enabledPlugins"})


class InProcess(Temp):
    """The same paths, driven in-process on the real file (so they are measured), with the config
    repo's HEAD supplied by a patched `ss.git` or a temp repo behind a patched `__file__`."""

    def setUp(self):
        super().setUp()
        self.mod = load_hook()

    def call(self, fn, *args):
        """(exit code or None, stdout, stderr) of fn(*args)."""
        out, err, code = io.StringIO(), io.StringIO(), None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                fn(*args)
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue(), err.getvalue()

    def main(self, payload):
        with mock.patch.object(sys, "stdin", io.StringIO(payload if isinstance(payload, str) else json.dumps(payload))):
            return self.call(self.mod.main)

    def shipped(self, settings=SHIPPED):
        text = None if settings is None else json.dumps(settings)
        return mock.patch.multiple(self.mod, config_root=lambda: "/repo"), \
            mock.patch.object(self.mod.ss, "git", lambda *a: text)

    def judge_user(self, content, settings=SHIPPED):
        path = self.write("home/.claude/settings.json", content)
        a, b = self.shipped(settings)
        with a, b:
            try:
                return self.mod.judge("user_settings", path)
            except Exception as e:
                return e

    def test_judge_user_settings(self):
        self.assertIsNone(self.judge_user(SHIPPED))
        self.assertIsNone(self.judge_user(dict(SHIPPED, permissions={"allow": ["x"]}, disableAllHooks=False)))
        self.assertIn("disableAllHooks", self.judge_user(dict(SHIPPED, disableAllHooks=True)))
        self.assertIn("alters hooks", self.judge_user({"hooks": {}}))
        self.assertIn("alters env, enabledPlugins", self.judge_user(dict(SHIPPED, env={"A": "1"}, enabledPlugins={"x": 1})))
        self.assertIsInstance(self.judge_user("{ not json"), ValueError)
        self.assertIsInstance(self.judge_user(SHIPPED, settings=None), ValueError)
        os.remove(os.path.join(self.td, "home", ".claude", "settings.json"))
        a, b = self.shipped()
        with a, b:
            self.assertIn("could not be read", self.mod.judge("user_settings", os.path.join(self.td, "gone.json")))

    def test_judge_project_settings(self):
        clean = self.write("p/.claude/settings.json", {"permissions": {}})
        risky = self.write("p/.claude/settings.local.json", {"env": {"A": "1"}, "hooks": {}})
        self.assertIsNone(self.mod.judge("project_settings", clean))
        self.assertIsNone(self.mod.judge("local_settings", os.path.join(self.td, "gone.json")))
        self.assertEqual(self.mod.judge("local_settings", risky), "the local settings change holds hooks, env.")
        fifo = os.path.join(self.td, "f.json")
        os.mkfifo(fifo)
        self.assertIn("could not be read", self.mod.judge("project_settings", fifo))

    def test_config_change_exits(self):
        path = self.write("p/.claude/settings.json", {"hooks": {}})
        self.assertEqual(self.call(self.mod.config_change, {"source": "skills", "file_path": path})[0], 0)
        code, _, err = self.call(self.mod.config_change, {"source": "project_settings", "file_path": path})
        self.assertEqual(code, 2)
        self.assertIn("hooks", err)
        for bad in (None, "relative.json"):
            code, _, err = self.call(self.mod.config_change, {"source": "project_settings", "file_path": bad})
            self.assertEqual((code, "could not be judged" in err), (2, True))
        with mock.patch.object(self.mod, "ss", None):
            code, _, err = self.call(self.mod.config_change, {"source": "local_settings", "file_path": path})
        self.assertEqual((code, "a guard helper could not load" in err), (2, True))
        clean = self.write("q/.claude/settings.json", {"permissions": {}})
        self.assertIsNone(self.call(self.mod.config_change, {"source": "project_settings", "file_path": clean})[0])

    def test_main_dispatch(self):
        self.assertEqual(self.main("not json")[0], 0)
        self.assertEqual(self.main([])[0], 0)
        self.assertEqual(self.main({"hook_event_name": "Other"})[0], 0)
        clean = self.write("q/.claude/settings.json", {"permissions": {}})
        self.assertEqual(self.main(change("project_settings", clean))[0], 0)
        self.write("r/.claude/settings.local.json", {"hooks": {}})
        code, out, _ = self.main({"hook_event_name": "Stop", "cwd": os.path.join(self.td, "r")})
        self.assertEqual(code, 0)
        self.assertIn("settings.local.json (hooks)", json.loads(out)["systemMessage"])
        code, out, _ = self.main({"hook_event_name": "Stop", "cwd": os.path.join(self.td, "q")})
        self.assertEqual((code, out), (0, ""))
        with mock.patch.object(self.mod, "ss", None):
            code, out, _ = self.main({"hook_event_name": "Stop", "cwd": self.td})
        self.assertIn("could not check", out)

    def test_stop_findings_names_unreadable_and_risky_files(self):
        self.write("s/.claude/settings.json", {"enabledPlugins": {"x": True}})
        os.makedirs(os.path.join(self.td, "s", ".claude"), exist_ok=True)
        os.mkfifo(os.path.join(self.td, "s", ".claude", "settings.local.json"))
        found = self.mod.stop_findings({"cwd": os.path.join(self.td, "s")})
        self.assertEqual(sorted(found), [".claude/settings.json (enabledPlugins)",
                                         ".claude/settings.local.json (unreadable)"])

    def test_config_root_and_shipped_set_from_a_temp_repo_behind_the_file(self):
        hook = Temp.config_repo(self)
        repo = os.path.dirname(os.path.dirname(os.path.dirname(hook)))
        with mock.patch.object(self.mod, "__file__", hook):
            self.assertEqual(self.mod.config_root(), repo)
            self.assertEqual(self.mod.shipped_guarded(), self.mod.guarded(SHIPPED))
        with mock.patch.object(self.mod, "__file__", os.path.join(self.td, "elsewhere", "settings-guard.py")):
            self.assertIsNone(self.mod.config_root())
            with self.assertRaises(ValueError):
                self.mod.shipped_guarded()
        with mock.patch.object(self.mod, "__file__", os.path.join(repo, "claude", "hooks", "settings-guard.py")):
            with mock.patch.object(self.mod.ss, "git", lambda *a: None):
                self.assertIsNone(self.mod.config_root())


class HelperMissing(Temp):
    def broken(self, how):
        hook = self.config_repo()
        helper = os.path.join(os.path.dirname(hook), "settings_sources.py")
        if how == "missing":
            os.remove(helper)
        else:
            with open(helper, "w") as f:
                f.write("def (:\n")
        return hook

    def test_a_helper_that_cannot_load_blocks_a_change_and_stop_says_it_could_not_check(self):
        for how in ("syntax error", "missing"):
            hook = self.broken(how)
            path = self.write("proj/.claude/settings.json", {"permissions": {}})
            rc, _, err = run(change("project_settings", path), hook=hook)
            self.assertEqual((rc, "a guard helper could not load" in err), (2, True), how)
            rc, out, err = run({"hook_event_name": "Stop", "cwd": self.td}, hook=hook)
            self.assertEqual(rc, 0, how)
            self.assertIn("could not check settings files", out + err)
            shutil.rmtree(os.path.join(self.td, "repo"))


class StopCheck(Temp):
    def stop(self, cwd, **extra):
        rc, out, err = run({"hook_event_name": "Stop", "session_id": "s1", "cwd": cwd, **extra})
        self.assertEqual(rc, 0, err)
        return json.loads(out)["systemMessage"] if out.strip() else ""

    def test_it_names_each_risky_or_unreadable_file_by_relative_path_and_key_never_a_value(self):
        self.write("proj/.claude/settings.json", {"hooks": {}, "env": {"A": SECRET}})
        fifo = os.path.join(self.td, "proj", ".claude", "settings.local.json")
        os.mkfifo(fifo)
        msg = self.stop(os.path.join(self.td, "proj"))
        self.assertIn(".claude/settings.json (hooks, env)", msg)
        self.assertIn(".claude/settings.local.json (unreadable)", msg)
        self.assertNotIn(SECRET, msg)
        self.assertNotIn(self.td, msg)

    def test_a_file_in_an_ancestor_and_a_risky_local_file_are_named(self):
        self.write("proj/.claude/settings.local.json", {"disableAllHooks": True})
        os.makedirs(os.path.join(self.td, "proj", "sub", "deep"))
        msg = self.stop(os.path.join(self.td, "proj", "sub", "deep"))
        self.assertIn("settings.local.json (disableAllHooks)", msg)
        self.assertIn("../../.claude/settings.local.json", msg)

    def test_it_is_quiet_when_every_file_is_clean_or_absent(self):
        self.write("proj/.claude/settings.json", {"permissions": {}})
        self.write("proj/.claude/settings.local.json", {"env": {}})
        self.assertEqual(self.stop(os.path.join(self.td, "proj")), "")

    def test_user_settings_files_are_not_project_files(self):
        mod = load_hook()
        home = os.path.join(self.td, "home")
        self.write("home/.claude/settings.json", {"hooks": {}})
        self.write("home/.claude/settings.local.json", {"env": {"A": "1"}})
        with mock.patch.object(mod.ss, "home", lambda: home):
            self.assertEqual(mod.stop_findings({"cwd": home}), [])
            self.assertEqual(mod.stop_findings({"cwd": os.path.join(home, "work")}), [])

    def test_an_error_while_checking_reports_it_could_not_check(self):
        mod = load_hook()
        with mock.patch.object(mod.ss, "project_dirs_or_raise", side_effect=RuntimeError("boom")):
            self.assertEqual(mod.stop_message({"cwd": self.td}), "settings-guard: could not check settings files")


def load_hook():
    spec = importlib.util.spec_from_file_location("settings_guard", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Registration(unittest.TestCase):
    def test_settings_json_registers_the_guard_on_config_change_and_stop(self):
        s = json.loads((ROOT / "claude" / "settings.json").read_text())
        command = 'python3 "$HOME/.claude/hooks/settings-guard.py"'
        cc = [e for e in s["hooks"]["ConfigChange"] if any(h["command"] == command for h in e["hooks"])]
        self.assertEqual(len(cc), 1)
        for source in ("user_settings", "project_settings", "local_settings"):
            self.assertTrue(re.fullmatch(cc[0]["matcher"], source), source)
        for source in ("policy_settings", "skills", ""):
            self.assertFalse(re.fullmatch(cc[0]["matcher"], source), source)
        self.assertTrue(any(h["command"] == command for e in s["hooks"]["Stop"] for h in e["hooks"]))
        self.assertTrue((HERE / "settings-guard.py").is_file())

    def test_the_manifest_ships_the_guard_and_its_test(self):
        rows = [ln.split("\t")[:2] for ln in (ROOT / "public-manifest.tsv").read_text().splitlines()]
        for name in ("settings-guard.py", "test_settings_guard.py"):
            self.assertIn([f"claude/hooks/{name}", "P"], rows)


if __name__ == "__main__":
    unittest.main()
