#!/usr/bin/env python3
"""Tests for public-text-guard.py.

Run: python3 claude/hooks/test_public_text_guard.py

The hook runs in a subprocess with a fake HOME (public-repo config, a denylist holding the
planted term, a STUB extra scanner), a PATH holding only git and a stub gitleaks, a throwaway
"public" repo with a worktree, and a plain repo. The real $HOME, scanner and denylist are never
read. Each covered gh form is tested with the planted term (deny) and a clean variant (allow).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOOK = HERE / "public-text-guard.py"
PRIVACY_CHECK = HERE.parent.parent / "scripts/privacy-check"
OWNER = "nicolu" "raschi"
PUBLIC = f"{OWNER}/ai-dev-workflow"
TERM = "planted-term"
# The hook runs with a minimal environment; a line tracer for the changed-line coverage count (a
# sitecustomize on PYTHONPATH, driven by COVER_*) must reach it. Empty in a normal run.
TRACE_ENV = {k: os.environ[k] for k in ("COVER_OUT", "COVER_FILES", "PYTHONPATH") if k in os.environ}
STUB_SCANNER = '''\
import sys
print("0 unexpected hits")
sys.exit(0)
'''


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "n", "GIT_COMMITTER_NAME": "n",
                        "GIT_AUTHOR_EMAIL": "n@example.com", "GIT_COMMITTER_EMAIL": "n@example.com"})


class Fixture(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name).resolve()
        self.home = self.root / "home"
        self.cfg = self.home / ".config/ai-workflow"
        self.tools = self.root / "tools"
        self.scanner = self.home / "private-scan/scan.py"
        for d in (self.cfg, self.tools, self.scanner.parent):
            d.mkdir(parents=True)
        self.scanner.write_text(STUB_SCANNER)
        (self.cfg / "extra-scanner").write_text(f"{self.scanner}\n")
        (self.cfg / "privacy-denylist").write_text(f"{TERM}\n")
        os.symlink(shutil.which("git"), self.tools / "git")
        gl = self.tools / "gitleaks"
        gl.write_text("#!/bin/sh\nexit 0\n")
        gl.chmod(0o755)
        self.pub = self.repo("pub")
        (self.pub / "scripts").mkdir()
        shutil.copy(PRIVACY_CHECK, self.pub / "scripts/privacy-check")
        git(self.pub, "add", "-A")
        git(self.pub, "commit", "-qm", "scripts")
        self.wt = self.root / "wt"
        git(self.pub, "worktree", "add", "-q", "-b", "feat", str(self.wt))
        self.plain = self.repo("plain")
        (self.cfg / "public-repo").write_text(f"{self.pub}\n")

    def repo(self, name):
        d = self.root / name
        d.mkdir()
        git(d, "init", "-q", "-b", "main")
        (d / "f").write_text("x\n")
        git(d, "add", "-A")
        git(d, "commit", "-qm", "init")
        return d

    def payload(self, tool, tool_input, cwd):
        return {"hook_event_name": "PreToolUse", "tool_name": tool, "cwd": str(cwd),
                "tool_input": tool_input}

    def run_hook(self, payload, raw=None, extra_env=None):
        env = {"HOME": str(self.home), "PATH": str(self.tools), "GIT_CONFIG_NOSYSTEM": "1",
               **TRACE_ENV, **(extra_env or {})}
        return subprocess.run([sys.executable, str(HOOK)],
                              input=raw if raw is not None else json.dumps(payload),
                              text=True, capture_output=True, env=env, timeout=60)

    def bash(self, command, cwd=None):
        return self.run_hook(self.payload("Bash", {"command": command}, cwd or self.pub))

    def edit(self, path, tool="Write", cwd=None):
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        return self.run_hook(self.payload(tool, {key: str(path)}, cwd or self.plain))

    def decision(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        if not proc.stdout.strip():
            return None
        return json.loads(proc.stdout)["hookSpecificOutput"]

    def assertDenied(self, proc, mentions=None):
        d = self.decision(proc)
        self.assertIsNotNone(d, f"expected a deny; stdout={proc.stdout!r} stderr={proc.stderr!r}")
        self.assertEqual(d["permissionDecision"], "deny")
        if mentions:
            self.assertIn(mentions, d["permissionDecisionReason"])

    def assertAllowed(self, proc):
        self.assertIsNone(self.decision(proc), proc.stdout)

    def covered(self, template, **kw):
        """template has {x}: the planted term must deny, a clean variant must allow."""
        cwd = kw.get("cwd")
        self.assertDenied(self.bash(template.format(x=TERM), cwd), "privacy-check")
        self.assertAllowed(self.bash(template.format(x="harmless words"), cwd))

    def write(self, name, text):
        p = self.pub / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p


class CoveredFormTests(Fixture):
    def test_pr_create_title_and_body(self):
        self.covered("gh pr create --title 'fix {x}' --body 'text'")
        self.covered("gh pr create --title t --body 'about {x}'")
        self.covered("gh pr create -t t -b 'about {x}'")
        self.covered("gh pr create --title=t --body='about {x}'")

    def test_pr_create_body_file(self):
        self.write("body-bad.md", f"has {TERM}\n")
        self.write("body-ok.md", "fine\n")
        self.assertDenied(self.bash("gh pr create --title t --body-file body-bad.md"), "privacy-check")
        self.assertAllowed(self.bash("gh pr create --title t --body-file body-ok.md"))
        self.assertDenied(self.bash("gh pr create --title t -F body-bad.md"))
        self.assertAllowed(self.bash("gh pr create --title t -F body-ok.md"))

    def test_a_missing_or_unreadable_body_file_is_denied(self):
        self.assertDenied(self.bash("gh pr create --title t --body-file nope.md"))

    def test_the_head_branch_and_base_are_scanned_too(self):
        self.covered("gh pr create --title t --body b --head feat-{x}")

    def test_issue_create_edit_comment_close(self):
        self.covered("gh issue create --title '{x}' --body b")
        self.covered("gh issue comment 3 --body '{x}'")
        self.covered("gh issue edit 3 --title '{x}'")
        self.covered("gh issue close 3 --comment '{x}'")
        self.covered("gh issue close 3 -c '{x}'")

    def test_pr_comment_review_merge_edit(self):
        self.covered("gh pr comment 4 --body '{x}'")
        self.covered("gh pr review 4 --comment --body '{x}'")
        self.covered("gh pr merge 4 --squash --subject '{x}'")
        self.covered("gh pr merge 4 --squash --body '{x}'")
        self.covered("gh pr edit 4 --add-label '{x}'")
        self.covered("gh pr edit 4 --body '{x}'")

    def test_release_notes_and_notes_file(self):
        self.covered("gh release create v1 --title t --notes '{x}'")
        self.write("n-bad.md", f"{TERM}\n")
        self.write("n-ok.md", "ok\n")
        self.assertDenied(self.bash("gh release create v1 --notes-file n-bad.md"))
        self.assertAllowed(self.bash("gh release create v1 --notes-file n-ok.md"))

    def test_release_asset_files_are_scanned(self):
        self.write("asset-bad.txt", f"{TERM}\n")
        self.write("asset-ok.txt", "ok\n")
        self.assertDenied(self.bash("gh release create v1 asset-bad.txt"))
        self.assertAllowed(self.bash("gh release create v1 asset-ok.txt"))

    def test_repo_description_and_label_names(self):
        self.covered("gh repo edit --description '{x}'")
        self.covered("gh label create '{x}' --color ff0000")
        self.covered("gh label create fine --description '{x}'")

    def test_gist_description_and_files(self):
        self.covered("gh gist create --desc '{x}'")
        self.write("g-bad.txt", f"{TERM}\n")
        self.write("g-ok.txt", "ok\n")
        self.assertDenied(self.bash("gh gist create g-bad.txt"))
        self.assertAllowed(self.bash("gh gist create g-ok.txt"))

    def test_gh_api_writes_inline_and_from_files(self):
        self.covered("gh api -X POST repos/o/r/issues -f title='{x}'")
        self.covered("gh api repos/o/r/issues -f body='{x}'")
        self.covered("gh api repos/o/r/issues --raw-field body='{x}'")
        self.covered("gh api repos/o/r/issues -F body='{x}'")
        self.covered("gh api repos/o/r/issues --field body='{x}'")
        self.write("in-bad.json", f'{{"body": "{TERM}"}}')
        self.write("in-ok.json", '{"body": "ok"}')
        self.assertDenied(self.bash("gh api repos/o/r/issues --input in-bad.json"))
        self.assertAllowed(self.bash("gh api repos/o/r/issues --input in-ok.json"))
        self.write("f-bad.txt", f"{TERM}\n")
        self.write("f-ok.txt", "ok\n")
        self.assertDenied(self.bash("gh api repos/o/r/issues -F body=@f-bad.txt"))
        self.assertAllowed(self.bash("gh api repos/o/r/issues -F body=@f-ok.txt"))

    def test_gh_api_graphql_query_field(self):
        self.covered("gh api graphql -f query='mutation {{ addComment(body: \"{x}\") }}'")

    def test_generic_hits_deny_too(self):
        self.assertDenied(self.bash("gh issue comment 3 --body 'mail bob@" "gmail.com'"), "email")

    def test_an_extra_scanner_hit_denies(self):
        self.scanner.write_text("import sys\nprint(\"BANNED   0.txt: 'x'\")\nsys.exit(1)\n")
        self.assertDenied(self.bash("gh issue comment 3 --body 'whatever text'"))

    def test_a_missing_extra_scanner_pointer_denies(self):
        (self.cfg / "extra-scanner").unlink()
        self.assertDenied(self.bash("gh issue comment 3 --body 'whatever text'"))


class ReadOnlyTests(Fixture):
    def test_read_only_gh_calls_are_allowed_in_a_public_checkout(self):
        for cmd in ("gh pr view 3", "gh pr view 3 --json title,body", "gh issue list",
                    "gh issue view 3 --comments", "gh pr status", "gh pr diff 3", "gh pr checks 3",
                    "gh repo view", "gh release list", "gh api repos/o/r/pulls",
                    "gh api repos/o/r/pulls --jq '.[].title'", "gh api -X GET repos/o/r/pulls",
                    "gh pr list -R " + PUBLIC, "gh auth status"):
            self.assertAllowed(self.bash(cmd))

    def test_gh_api_with_body_fields_is_a_write(self):
        self.assertDenied(self.bash(f"gh api repos/o/r/pulls -f title={TERM}"))

    def test_gh_api_with_a_non_get_method_is_a_write(self):
        self.assertDenied(self.bash(f"gh api -X POST repos/o/r/issues/1/comments -f body={TERM}"))
        self.assertDenied(self.bash("gh api --method=POST repos/o/r/issues -f body=$HOME"))

    def test_non_gh_commands_in_a_public_checkout_are_allowed(self):
        for cmd in ("ls -la", "git status", "python3 -c 'print(1)'", "echo hello", "which gh",
                    "bash -c 'echo hi'", "git commit -m 'update the docs'"):
            self.assertAllowed(self.bash(cmd))


class UnresolvableFormTests(Fixture):
    def test_command_substitution_backticks_and_variables(self):
        for body in ("$(cat body.txt)", "`cat body.txt`", "$BODY", "${BODY}", "pre-$(date)"):
            self.assertDenied(self.bash(f'gh issue comment 3 --body "{body}"'), "resolve")

    def test_a_substitution_outside_the_gh_segment_still_denies(self):
        self.assertDenied(self.bash("gh issue comment 3 --body ok $(echo hi)"))

    def test_heredocs_and_here_strings(self):
        self.assertDenied(self.bash("gh issue comment 3 --body-file - <<EOF\ntext\nEOF"), "resolve")
        self.assertDenied(self.bash("gh issue comment 3 --body-file - <<< text"))
        self.assertDenied(self.bash("gh issue comment 3 --body-file - < body.txt"))

    def test_dash_as_a_file(self):
        for cmd in ("gh issue comment 3 --body-file -", "gh pr create --title t -F -",
                    "gh api repos/o/r/issues --input -", "gh gist create -",
                    "gh release create v1 --notes-file -", "gh api repos/o/r/issues -F body=@-"):
            self.assertDenied(self.bash(cmd), "resolve")

    def test_shell_dash_c(self):
        for sh in ("bash", "sh", "zsh"):
            self.assertDenied(self.bash(f"{sh} -c 'gh issue create --title t --body b'"), "resolve")
            self.assertDenied(self.bash(f"{sh} -c 'gh issue view 3'"), "resolve")
        self.assertDenied(self.bash("bash -lc 'gh issue view 3'"))

    def test_gh_behind_a_pipe_or_a_separator(self):
        for cmd in ("echo hi | gh issue comment 3 -F -", "echo hi | gh issue view 3",
                    "git push; gh pr create --title t", "git push && gh pr create --title t",
                    "false || gh pr create --title t", "(gh pr create --title t)",
                    "xargs gh issue close < list", "sudo gh issue close 3", "watch gh pr status"):
            self.assertDenied(self.bash(cmd), "resolve")

    def test_a_gh_before_a_separator_is_still_checked_on_its_own(self):
        self.assertDenied(self.bash(f"gh issue comment 3 --body {TERM} | cat"), "privacy-check")
        self.assertAllowed(self.bash("gh pr view 3 | head -5"))
        self.assertAllowed(self.bash("gh pr view 3 > out.txt"))

    def test_leading_cd_exports_and_assignments_are_fine(self):
        self.assertAllowed(self.bash(f"cd {self.pub} && gh pr view 3", cwd=self.plain))
        self.assertAllowed(self.bash("export FOO=1; gh pr view 3"))
        self.assertAllowed(self.bash("FOO=1 gh pr view 3"))

    def test_a_script_run_from_the_public_checkout_that_contains_gh(self):
        self.write("tools/post.sh", "#!/bin/sh\ngh issue create --title t --body b\n")
        self.write("tools/ok.sh", "#!/bin/sh\necho hello\n")
        self.write("tools/post.py", "import subprocess\nsubprocess.run(['gh', 'pr', 'list'])\n")
        os.chmod(self.pub / "tools/post.sh", 0o755)
        os.chmod(self.pub / "tools/ok.sh", 0o755)
        for cmd in ("bash tools/post.sh", "sh tools/post.sh", "./tools/post.sh", "tools/post.sh",
                    f"{self.pub}/tools/post.sh", "python3 tools/post.py"):
            self.assertDenied(self.bash(cmd), "resolve")
        for cmd in ("bash tools/ok.sh", "./tools/ok.sh", "bash -x tools/ok.sh"):
            self.assertAllowed(self.bash(cmd))

    def test_a_script_that_cannot_be_read_is_denied_in_a_public_checkout(self):
        self.assertDenied(self.bash("./tools/missing.sh"))

    def test_a_write_with_no_extractor_is_denied(self):
        for cmd in ("gh secret set TOKEN", "gh workflow run ci.yml", "gh variable set X",
                    "gh repo delete o/r", "gh alias set a b", "gh extension install o/r",
                    "gh ssh-key add key.pub"):
            self.assertDenied(self.bash(cmd), "extract")


class WhereItAppliesTests(Fixture):
    def test_a_non_public_cwd_is_not_guarded(self):
        self.assertAllowed(self.bash(f"gh issue comment 3 --body '{TERM}'", cwd=self.plain))
        self.assertAllowed(self.bash("bash -c 'gh issue view 3'", cwd=self.plain))
        self.assertAllowed(self.bash("echo hi | gh issue comment 3 -F -", cwd=self.plain))

    def test_a_worktree_of_the_public_repo_is_guarded(self):
        self.assertDenied(self.bash(f"gh issue comment 3 --body '{TERM}'", cwd=self.wt))
        self.assertAllowed(self.bash("gh issue comment 3 --body 'fine'", cwd=self.wt))

    def test_a_subdirectory_of_the_public_checkout_is_guarded(self):
        (self.pub / "sub").mkdir()
        self.assertDenied(self.bash(f"gh issue comment 3 --body '{TERM}'", cwd=self.pub / "sub"))

    def test_dash_R_or_repo_naming_the_public_repo_guards_a_plain_cwd(self):
        for flag in (f"-R {PUBLIC}", f"--repo {PUBLIC}", f"--repo={PUBLIC}", f"-R{PUBLIC}"):
            self.assertDenied(self.bash(f"gh issue comment 3 {flag} --body '{TERM}'", cwd=self.plain))
            self.assertAllowed(self.bash(f"gh issue comment 3 {flag} --body 'fine'", cwd=self.plain))
        self.assertAllowed(self.bash(f"gh issue comment 3 -R {OWNER}/other --body '{TERM}'",
                                     cwd=self.plain))

    def test_a_url_or_api_path_naming_the_public_repo_guards_a_plain_cwd(self):
        self.assertDenied(self.bash(
            f"gh issue comment https://github.com/{PUBLIC}/issues/3 --body '{TERM}'", cwd=self.plain))
        self.assertDenied(self.bash(
            f"gh api repos/{PUBLIC}/issues -f body='{TERM}'", cwd=self.plain))

    def test_GH_REPO_inline_or_exported_guards_a_plain_cwd(self):
        self.assertDenied(self.bash(f"GH_REPO={PUBLIC} gh issue comment 3 --body '{TERM}'",
                                    cwd=self.plain))
        self.assertDenied(self.bash(f"export GH_REPO={PUBLIC}; gh issue comment 3 --body '{TERM}'",
                                    cwd=self.plain))
        self.assertAllowed(self.bash(f"GH_REPO={OWNER}/other gh issue comment 3 --body '{TERM}'",
                                     cwd=self.plain))

    def test_a_cd_into_the_public_checkout_guards_the_command(self):
        self.assertDenied(self.bash(f"cd {self.pub} && gh issue comment 3 --body '{TERM}'",
                                    cwd=self.plain))
        self.assertAllowed(self.bash(f"cd {self.plain} && gh issue comment 3 --body '{TERM}'",
                                     cwd=self.pub))

    def test_no_public_repo_config_and_no_origin_means_nothing_is_guarded(self):
        (self.cfg / "public-repo").unlink()
        self.assertAllowed(self.bash(f"gh issue comment 3 --body '{TERM}'", cwd=self.pub))

    def test_a_matching_origin_alone_guards_the_checkout(self):
        (self.cfg / "public-repo").unlink()
        git(self.pub, "remote", "add", "origin", f"git@github.com:{PUBLIC}.git")
        self.assertDenied(self.bash(f"gh issue comment 3 --body '{TERM}'", cwd=self.pub))


class FailClosedTests(Fixture):
    def test_a_missing_privacy_check_denies(self):
        os.remove(self.pub / "scripts/privacy-check")
        self.assertDenied(self.bash("gh issue comment 3 --body fine"), "privacy-check")

    def test_a_missing_denylist_denies_through_the_scripts_own_fail_closed(self):
        (self.cfg / "privacy-denylist").unlink()
        self.assertDenied(self.bash("gh issue comment 3 --body fine"))

    def test_a_missing_gitleaks_denies(self):
        (self.tools / "gitleaks").unlink()
        self.assertDenied(self.bash("gh issue comment 3 --body fine"))

    def test_the_script_comes_from_the_configured_clone_not_the_worktree(self):
        (self.wt / "scripts/privacy-check").write_text("#!/bin/sh\nexit 0\n")
        self.assertDenied(self.bash(f"gh issue comment 3 --body '{TERM}'", cwd=self.wt))

    def test_a_bad_payload_is_allowed_silently(self):
        self.assertAllowed(self.run_hook(None, raw="not json"))
        self.assertAllowed(self.run_hook(self.payload("Bash", {}, self.pub)))

    def test_an_unparseable_shell_line_with_gh_in_a_public_checkout_is_denied(self):
        self.assertDenied(self.bash("gh issue comment 3 --body 'unterminated"))
        self.assertAllowed(self.bash("echo 'unterminated"))


class ExternalScriptTests(Fixture):
    """6b-F01: in a public cwd every invoked script is inspected, wherever it lives."""

    def setUp(self):
        super().setUp()
        self.ext = self.root / "ext"
        self.ext.mkdir()
        (self.ext / "post.sh").write_text("#!/bin/sh\ngh issue create --title t\n")
        (self.ext / "post.py").write_text("import subprocess\nsubprocess.run(['gh', 'pr', 'list'])\n")
        (self.ext / "ok.sh").write_text("#!/bin/sh\necho hello\n")
        for n in ("post.sh", "ok.sh"):
            os.chmod(self.ext / n, 0o755)

    def test_a_script_outside_the_public_checkout_that_contains_gh_is_denied(self):
        for cmd in (f"bash {self.ext}/post.sh", f"sh {self.ext}/post.sh", f"{self.ext}/post.sh",
                    f"python3 {self.ext}/post.py", f"env FOO=1 {self.ext}/post.sh"):
            self.assertDenied(self.bash(cmd), "resolve")

    def test_a_script_outside_without_gh_is_allowed(self):
        for cmd in (f"bash {self.ext}/ok.sh", f"{self.ext}/ok.sh"):
            self.assertAllowed(self.bash(cmd))

    def test_compiled_binaries_and_missing_outside_paths_are_not_scripts(self):
        self.assertAllowed(self.bash("/bin/ls"))
        self.assertAllowed(self.bash(f"{self.ext}/missing.sh"))

    def test_a_non_public_cwd_does_not_inspect_scripts(self):
        self.assertAllowed(self.bash(f"bash {self.ext}/post.sh", cwd=self.plain))

    def test_a_fifo_script_is_denied_without_blocking(self):
        fifo = self.ext / "fifo.sh"
        os.mkfifo(fifo)
        self.assertDenied(self.bash(f"bash {fifo}"))


class CwdResolutionTests(Fixture):
    """5s #3: pushd, unresolvable cd targets, GIT_DIR / GIT_WORK_TREE."""

    def test_pushd_is_treated_like_cd(self):
        self.assertDenied(self.bash(f"pushd {self.pub} && gh issue comment 3 --body '{TERM}'",
                                    cwd=self.plain), "privacy-check")
        self.assertAllowed(self.bash(f"pushd {self.pub} && gh issue comment 3 --body fine",
                                     cwd=self.plain))
        self.assertAllowed(self.bash(f"pushd {self.plain} && gh issue comment 3 --body '{TERM}'",
                                     cwd=self.pub))

    def test_cd_and_pushd_options_are_skipped(self):
        self.assertDenied(self.bash(f"cd -P {self.pub} && gh issue comment 3 --body '{TERM}'",
                                    cwd=self.plain))

    def test_an_unresolvable_cd_or_pushd_target_before_a_gh_call_is_denied(self):
        for pre in ("cd $DIR", "cd ${DIR}/x", 'cd "$(pwd)"', "cd `pwd`", "cd ~root", "cd -",
                    "pushd $DIR", "pushd -", "pushd ~root", "popd"):
            self.assertDenied(self.bash(f"{pre} && gh issue view 3", cwd=self.plain), "resolve")

    def test_an_unresolvable_cd_without_a_gh_call_is_fine(self):
        self.assertAllowed(self.bash("cd $DIR && ls", cwd=self.plain))
        self.assertAllowed(self.bash(f"cd ~ && gh issue view 3", cwd=self.plain))

    def test_git_dir_and_git_work_tree_name_the_repo_gh_will_use(self):
        git_dir = self.pub / ".git"
        for prefix in (f"GIT_DIR={git_dir} ", f"GIT_WORK_TREE={self.pub} ",
                       f"export GIT_DIR={git_dir}; ", f"export GIT_WORK_TREE={self.pub}; "):
            self.assertDenied(self.bash(f"{prefix}gh issue comment 3 --body '{TERM}'", cwd=self.plain),
                              "privacy-check")
            self.assertAllowed(self.bash(f"{prefix}gh issue comment 3 --body fine", cwd=self.plain))
        self.assertAllowed(self.bash(
            f"GIT_DIR={self.plain}/.git gh issue comment 3 --body '{TERM}'", cwd=self.plain))


class RoundTwoBypassTests(Fixture):
    """Audit round 2: eval, source, a shell fed from stdin, pushd +N, CDPATH."""

    def setUp(self):
        super().setUp()
        self.ext = self.root / "ext2"
        self.ext.mkdir()
        (self.ext / "s.sh").write_text("gh pr comment 1 -b secret\n")
        (self.ext / "ok.sh").write_text("echo hello\n")
        self.write("s.sh", "gh pr comment 1 -b secret\n")

    def test_eval_of_a_string_containing_gh_is_unresolvable(self):
        for cmd in ("eval 'gh pr comment 1 -b secret'", "eval gh pr comment 1 -b secret",
                    'eval "gh issue view 3"', "eval 'echo hi; gh pr list'"):
            self.assertDenied(self.bash(cmd), "resolve")
        self.assertAllowed(self.bash("eval 'echo hi'"))
        self.assertAllowed(self.bash("eval 'gh issue comment 3 --body x'", cwd=self.plain))

    def test_source_and_dot_inspect_the_file_like_a_script(self):
        for cmd in (f"source {self.ext}/s.sh", f". {self.ext}/s.sh", "source s.sh", ". s.sh",
                    "source ./s.sh"):
            self.assertDenied(self.bash(cmd), "resolve")
        self.assertAllowed(self.bash(f"source {self.ext}/ok.sh"))
        self.assertAllowed(self.bash(f". {self.ext}/ok.sh"))
        self.assertAllowed(self.bash(f"source {self.ext}/s.sh", cwd=self.plain))

    def test_a_shell_fed_from_stdin_is_unresolvable_in_a_guarded_context(self):
        for cmd in (f"bash < {self.ext}/s.sh", f"sh < {self.ext}/s.sh", f"zsh < {self.ext}/s.sh",
                    f"cat {self.ext}/s.sh | sh", f"cat {self.ext}/s.sh | bash",
                    f"cat {self.ext}/s.sh | zsh", f"cat {self.ext}/s.sh | bash -s",
                    f"echo hi | sh -e"):
            self.assertDenied(self.bash(cmd), "resolve")
            self.assertAllowed(self.bash(cmd, cwd=self.plain))

    def test_a_shell_running_a_named_file_is_not_a_stdin_shell(self):
        self.assertAllowed(self.bash(f"bash {self.ext}/ok.sh"))

    def test_pushd_by_index_and_cdpath_make_the_cwd_unresolvable(self):
        for pre in (f"pushd {self.pub}; pushd {self.plain}; pushd +1", "pushd -1", "pushd +0",
                    f"export CDPATH={self.root}; cd pub", f"CDPATH={self.root} cd pub",
                    f"export CDPATH=:; cd pub"):
            self.assertDenied(self.bash(f"{pre}; gh pr comment 1 -b secret", cwd=self.plain), "resolve")
        self.assertAllowed(self.bash("export CDPATH=:; cd ~; ls", cwd=self.plain))

    def test_a_cd_that_may_not_take_effect_or_is_wrapped_is_unresolvable(self):
        # Re-audits #4-#6: from the public checkout, a cd out of it the guard cannot trust.
        for pre in (f"(cd {self.plain}); ", f"cd {self.plain} | true; ", f"true || cd {self.plain}; ",
                    f"{{ cd {self.plain}; }} && "):
            with self.subTest(pre=pre):
                self.assertDenied(self.bash(f"{pre}gh pr comment 1 -b fine"), "resolve")
        # Followed: this guard unwraps builtin/time and knows zsh's chdir.
        for pre in ("cd", "builtin cd", "time cd", "chdir"):
            with self.subTest(pre=pre):
                self.assertAllowed(self.bash(f"{pre} {self.plain} && gh pr comment 1 -b fine"))
        self.assertDenied(self.bash(f"chdir {self.pub} && gh pr comment 1 -b {TERM}",
                                    cwd=self.plain), "privacy-check")

    def test_a_computed_command_name_makes_the_cwd_unresolvable(self):
        # Re-audit #7: `$'cd'`, a backtick or a variable may be a cd into the public checkout.
        for pre in (f"$'cd' {self.pub} && ", f"`echo cd` {self.pub} && ",
                    f'C=cd; "$C" {self.pub} && '):
            with self.subTest(pre=pre):
                self.assertDenied(self.bash(f"{pre}gh pr comment 1 -b fine", cwd=self.plain))


class StrictReadOnlyTests(Fixture):
    """5s #4: read-only means a known group with a read verb, nothing else."""

    def test_unknown_or_single_word_groups_are_denied_as_having_no_extractor(self):
        for cmd in ("gh co 123", "gh myalias", "gh co view", "gh status", "gh pr", "gh frob list"):
            self.assertDenied(self.bash(cmd), "extract")

    def test_alias_set_and_import_are_denied_while_listing_is_a_read(self):
        self.assertDenied(self.bash("gh alias set co 'pr checkout'"), "extract")
        self.assertDenied(self.bash("gh alias import aliases.yml"), "extract")
        self.assertAllowed(self.bash("gh alias list"))

    def test_known_groups_with_read_verbs_stay_allowed(self):
        for cmd in ("gh pr view 1", "gh issue list", "gh run view 5", "gh workflow list",
                    "gh release list", "gh repo view", "gh gist view abc", "gh label list",
                    "gh pr status", "gh pr diff 1", "gh pr checks 1", "gh --version"):
            self.assertAllowed(self.bash(cmd))

    def test_non_guarded_contexts_are_unaffected(self):
        self.assertAllowed(self.bash("gh co 123", cwd=self.plain))


class FileOperandTests(Fixture):
    """5s #7 and #9: globs, non-text uploads, non-regular files."""

    def test_glob_characters_in_upload_operands_or_file_flags_are_unresolvable(self):
        self.write("a.txt", "x\n")
        for cmd in ("gh release create v1 'dist/*.zip'", "gh release upload v1 'a?.txt'",
                    "gh gist create 'a[12].txt'", "gh issue comment 3 --body-file 'b*.md'",
                    "gh release create v1 --notes-file 'n?.md'", "gh pr create --title t -F 'x[1].md'"):
            self.assertDenied(self.bash(cmd), "glob")

    def test_glob_characters_in_ordinary_text_are_fine(self):
        for cmd in ("gh issue comment 3 --body 'is this ok? *bold* [x] done'",
                    "gh pr create --title 'what?' --body '[ ] todo'",
                    "gh release create v1 --notes 'a*b' --title 'v[1]'",
                    "gh gist create --desc 'how? *really*'"):
            self.assertAllowed(self.bash(cmd))

    def test_a_non_utf8_upload_or_body_file_is_denied(self):
        (self.pub / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x01")
        (self.pub / "latin.txt").write_bytes(b"caf\xe9\n")
        for cmd in ("gh release create v1 pic.png", "gh release upload v1 pic.png",
                    "gh gist create pic.png", "gh gist create latin.txt",
                    "gh issue comment 3 --body-file pic.png", "gh issue comment 3 --body-file latin.txt"):
            self.assertDenied(self.bash(cmd), "UTF-8")

    def test_only_regular_files_are_read_and_a_fifo_does_not_block(self):
        fifo = self.pub / "pipe.md"
        os.mkfifo(fifo)
        for cmd in ("gh issue comment 3 --body-file pipe.md", "gh gist create pipe.md",
                    "gh release create v1 pipe.md", "gh api repos/o/r/issues --input pipe.md",
                    "gh api repos/o/r/issues -F body=@pipe.md", "gh pr create --title t -F pipe.md"):
            self.assertDenied(self.bash(cmd), "regular")

    def test_an_upload_directory_operand_is_denied(self):
        (self.pub / "dist").mkdir()
        self.assertDenied(self.bash("gh release create v1 dist"), "regular")


class ResolvedConfigTargetTests(Fixture):
    """5s #8: the real files behind the links in the config dir are protected too."""

    def setUp(self):
        super().setUp()
        self.elsewhere = self.root / "elsewhere"
        self.elsewhere.mkdir()
        self.real = self.elsewhere / "trusted.txt"
        self.real.write_text("owner\n")
        os.symlink(self.real, self.cfg / "trusted-commenters")
        self.realdir = self.elsewhere / "projects"
        self.realdir.mkdir()
        (self.realdir / "p.md").write_text("x\n")
        os.symlink(self.realdir, self.cfg / "projects")

    def test_write_edit_and_notebookedit_to_a_resolved_target_are_denied(self):
        for tool in ("Write", "Edit", "NotebookEdit"):
            self.assertDenied(self.edit(self.real, tool, cwd=self.plain), "ai-workflow")
            self.assertDenied(self.edit(self.realdir / "p.md", tool, cwd=self.plain))
            self.assertDenied(self.edit(self.realdir / "new.md", tool, cwd=self.plain))

    def test_bash_write_forms_on_a_resolved_target_are_denied(self):
        for cmd in (f"echo x > {self.real}", f"echo x >> {self.real}", f"rm {self.real}",
                    f"mv {self.real} /tmp/x", f"cp /tmp/x {self.real}", f"tee {self.real}",
                    f"rm {self.realdir}/p.md", f"echo x > {self.realdir}/new.md"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_neighbours_of_a_resolved_target_are_not_protected(self):
        self.assertAllowed(self.edit(self.elsewhere / "other.txt", cwd=self.plain))
        self.assertAllowed(self.bash(f"echo x > {self.elsewhere}/other.txt", cwd=self.plain))
        self.assertAllowed(self.bash(f"cat {self.real}", cwd=self.plain))


class RegistrationTests(unittest.TestCase):
    def test_settings_registers_the_hook_for_bash_the_edit_tools_and_mcp_calls(self):
        settings = json.loads((HERE.parent / "settings.json").read_text())
        command = 'python3 "$HOME/.claude/hooks/public-text-guard.py"'
        matchers = {entry["matcher"] for entry in settings["hooks"]["PreToolUse"]
                    for h in entry["hooks"] if h["command"] == command and h["timeout"] == 10}
        self.assertEqual(matchers, {"Bash", "Edit|Write|NotebookEdit", "mcp__.*"})

    def test_the_outside_text_rule_is_in_the_skill_and_the_global_instructions(self):
        for rel in ("skills/gh-pr-comments-fixer/SKILL.md", "CLAUDE.md"):
            text = (HERE.parent / rel).read_text()
            for needle in ("trusted-commenters", "public-repo", "data"):
                self.assertIn(needle, text, f"{needle} missing from {rel}")

    def test_the_shared_helper_ships_next_to_the_hooks(self):
        self.assertTrue((HERE / "public_checkout.py").is_file())


class InternalErrorTests(Fixture):
    """Run main() in-process with a classifier that blows up."""

    def run_main(self, command, cwd, breaks="classify"):
        import contextlib
        import importlib.util
        import io
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("public_text_guard_inproc", str(HOOK))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        def boom(*a, **k):
            raise RuntimeError("boom")
        setattr(mod, breaks, boom)
        payload = json.dumps(self.payload("Bash", {"command": command}, cwd))
        out, saved = io.StringIO(), (sys.stdin, os.environ.get("HOME"))
        sys.stdin = io.StringIO(payload)
        os.environ["HOME"] = str(self.home)
        try:
            with contextlib.redirect_stdout(out):
                try:
                    mod.main()
                except SystemExit:
                    pass
        finally:
            sys.stdin = saved[0]
            os.environ["HOME"] = saved[1]
        return out.getvalue()

    def test_an_internal_error_in_a_guarded_case_denies(self):
        out = self.run_main("gh issue comment 3 --body fine", self.pub)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_an_internal_error_where_nothing_is_guarded_allows(self):
        self.assertEqual(self.run_main("gh issue comment 3 --body fine", self.plain), "")
        self.assertEqual(self.run_main("ls", self.pub, breaks="build_segments"), "")


class ConfigDirTests(Fixture):
    def test_write_edit_and_notebookedit_under_the_config_dir_are_denied_everywhere(self):
        for tool in ("Write", "Edit", "NotebookEdit"):
            for name in ("public-repo", "privacy-denylist", "new-file", "projects/x/y"):
                self.assertDenied(self.edit(self.cfg / name, tool, cwd=self.plain), "ai-workflow")
            self.assertDenied(self.edit(self.cfg / "public-repo", tool, cwd=self.pub))

    def test_dotdot_and_symlink_paths_into_the_config_dir_are_denied(self):
        self.assertDenied(self.edit(self.cfg / "projects/../public-repo"))
        real = self.root / "real.txt"
        real.write_text("x")
        os.symlink(real, self.cfg / "linked")
        self.assertDenied(self.edit(self.cfg / "linked"))
        os.symlink(self.cfg, self.root / "alias")
        self.assertDenied(self.edit(self.root / "alias/public-repo"))

    def test_other_paths_are_allowed(self):
        self.assertAllowed(self.edit(self.plain / "f"))
        self.assertAllowed(self.edit(self.home / ".config/zed/settings.json"))
        self.assertAllowed(self.edit(self.home / ".config/ai-workflow-notes"))

    def test_bash_redirections_rm_and_mv_on_the_config_dir_are_denied_everywhere(self):
        targets = ("~/.config/ai-workflow/public-repo", "$HOME/.config/ai-workflow/public-repo",
                   "${HOME}/.config/ai-workflow/public-repo", f"{self.cfg}/public-repo")
        for t in targets:
            for cmd in (f"echo x > {t}", f"echo x >> {t}", f"echo x >{t}", f"rm {t}", f"rm -f {t}",
                        f"mv {t} /tmp/x", f"mv /tmp/x {t}", f"cp /tmp/x {t}", f"tee {t}",
                        f"ln -sf /tmp/x {t}", f"echo x 2> {t}"):
                self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_relative_paths_resolve_against_the_cwd(self):
        self.assertDenied(self.bash("echo x > public-repo", cwd=self.cfg))
        self.assertDenied(self.bash(f"cd {self.cfg} && rm public-repo", cwd=self.plain))

    def test_reading_the_config_dir_is_allowed(self):
        for cmd in (f"cat {self.cfg}/public-repo", "ls ~/.config/ai-workflow", "grep x ~/.config/ai-workflow/*",
                    "echo x > ~/.config/ai-workflow-notes", f"echo x > {self.plain}/out.txt"):
            self.assertAllowed(self.bash(cmd, cwd=self.plain))

    def test_lefthook_local_is_denied_in_a_public_checkout_only(self):
        for name in ("lefthook-local.yml", ".lefthook-local.yml", "lefthook-local.yaml"):
            self.assertDenied(self.edit(self.pub / name, cwd=self.pub), "lefthook-local")
            self.assertDenied(self.edit(self.wt / name, "Edit", cwd=self.wt), "lefthook-local")
            self.assertAllowed(self.edit(self.plain / name, cwd=self.plain))
        self.assertDenied(self.edit(self.pub / "new-dir/lefthook-local.yml", cwd=self.pub))
        # Since AC 20 (PR 5) every lefthook* file of a public checkout is its git plumbing.
        self.assertDenied(self.edit(self.pub / "lefthook.yml", cwd=self.pub), PLUMBING)
        self.assertAllowed(self.edit(self.plain / "lefthook.yml", cwd=self.plain))

    def test_lefthook_local_bash_writes_in_a_public_checkout_are_denied(self):
        self.assertDenied(self.bash("echo 'pre-push: {}' > lefthook-local.yml"))
        self.assertDenied(self.bash("rm lefthook-local.yml"))
        self.assertDenied(self.bash("mv x lefthook-local.yml"))
        self.assertAllowed(self.bash("echo 'pre-push: {}' > lefthook-local.yml", cwd=self.plain))
        self.assertAllowed(self.bash("cat lefthook-local.yml"))


class ParserHoleTests(Fixture):
    """Spec 2026-11-public-split-guard-gaps AC 0a: forms bash runs but shlex misreads."""

    def cfg_forms(self):
        return ("~/.config/ai-workflow/public-repo", f"{self.cfg}/public-repo")

    def test_a_mid_word_hash_does_not_hide_the_next_command(self):
        for t in self.cfg_forms():
            for cmd in (f"echo x#; rm {t}", f"a#b; rm {t}", f"echo a\\ #b; rm {t}"):
                self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_a_real_comment_still_ends_the_command(self):
        self.assertAllowed(self.bash(f"echo ok # rm {self.cfg}/public-repo", cwd=self.plain))
        self.assertAllowed(self.bash("echo ok # don't\necho fine", cwd=self.plain))

    def test_ansi_c_quotes_substitutions_and_shell_c_naming_the_config_dir_are_denied(self):
        for t in self.cfg_forms():
            for cmd in (f"$'\\'' ; rm {t} ; echo \\'", f'echo "$(rm {t})"', f'echo "`rm {t}`"',
                        f'bash -c "rm {t}"', f'cat "$(chmod 000 {t})"'):
                self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_plain_reads_of_the_config_dir_stay_allowed(self):
        for cmd in (f"cat {self.cfg}/public-repo", "ls ~/.config/ai-workflow",
                    "grep x ~/.config/ai-workflow/*", f"find {self.cfg} -name x",
                    f"cat {self.cfg}/public-repo | wc -l", "echo x > ~/.config/ai-workflow-notes"):
            self.assertAllowed(self.bash(cmd, cwd=self.plain))

    def test_reads_with_an_exec_option_or_an_output_redirect_are_denied(self):
        for cmd in (f"rg --pre=rm x {self.cfg}", f"rg --pre rm x {self.cfg}",
                    f"find {self.cfg} -delete", f"find {self.cfg} -exec rm {{}} +",
                    f"cat {self.cfg}/public-repo > {self.cfg}/public-repo"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_comment_stripping_cannot_hide_code_behind_ansi_c_quotes_or_heredocs(self):
        c = self.cfg
        for cmd in (f"echo $'\\' #'; rm -rf {c}", f"cat <<E\n'\nE\necho ' #'; rm -rf {c}"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_zsh_qualifiers_functions_and_groups_naming_the_config_dir_are_denied(self):
        c = self.cfg
        for cmd in (f"cat {c}/*(e:'rm $REPLY':)", f'cat() {{ rm -rf "$@"; }}; cat {c}',
                    f"{{ rm -rf {c}; }}", f"(cat {c}/public-repo)"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_a_read_head_behind_a_wrapper_a_path_or_an_env_prefix_is_not_a_plain_read(self):
        c = self.cfg
        for cmd in (f"env '-Srm -rf {c}' cat", f"PATH=/tmp cat {c}/public-repo",
                    f"/tmp/x/cat {c}/public-repo", f"RIPGREP_CONFIG_PATH=/tmp/r rg x {c}"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_globs_braces_dotdot_and_bare_names_count_as_naming_the_config_dir(self):
        c = self.cfg
        for cmd in (f"rm -rf {c}*", f"rm -rf {c}{{,}}", 'bash -c "rm -rf ~/.config/ai-work*"',
                    f"rm -rf {c}/x/../../ai-workflow", "cd ~/.config; bash -c 'rm -rf ai-workflow'"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_an_assignment_naming_the_config_dir_is_not_hidden_by_an_earlier_read(self):
        self.assertDenied(self.bash(f"cat {self.cfg}/x; D={self.cfg}; rm -rf $D", cwd=self.plain),
                          "ai-workflow")

    def test_an_unparseable_command_naming_the_config_dir_by_glob_or_case_is_denied(self):
        for cmd in ("echo $'\\''; rm -rf ~/.config/ai-work*", "echo $'\\''; rm -rf ~/.config/AI-WORKFLOW"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_brace_groups_and_ansi_c_fragments_still_name_the_config_dir(self):
        for cmd in ("rm -rf ~/.config/ai-work{flow,}", "rm -rf ~/.config/ai-{workflow,x}",
                    "rm -rf ~/.config/ai-work$'flow'"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_every_segment_must_be_a_plain_read_when_the_config_dir_is_named(self):
        c = self.cfg
        for cmd in (f"export PATH=/tmp; cat {c}/public-repo", f"export RIPGREP_CONFIG_PATH=/tmp/r; rg x {c}",
                    f"hash cat=/bin/rm; cat {c}", f"functions[cat]=x; cat {c}",
                    f"ls -d {c} | xargs rm -rf"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")
        self.assertAllowed(self.bash(f"cd {self.plain} && cat {c}/public-repo | wc -l", cwd=self.plain))

    def test_a_brace_list_holding_the_config_dir_name_is_denied(self):
        for cmd in ("rm -rf ~/.config/{ai-workflow,foo}", "cp x ~/.config/{ai-workflow/public-repo,y}",
                    "echo x > ~/.config/{ai-workflow,z}/f"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_a_writer_glob_over_the_parent_that_matches_the_config_dir_is_denied(self):
        for cmd in ("rm -rf ~/.config/*", "rm -rf ~/.config/a*", "cd ~/.config && rm -rf *"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")
        self.assertAllowed(self.bash("rm -rf ~/.config/zz*", cwd=self.plain))

    def test_writes_to_a_folder_above_the_config_dir_are_denied(self):
        for cmd in ("rm -rf ~/.config", "rm -rf ~/.c*", "mv ~/.config ~/x", "cd ~ && rm -rf .config",
                    "rm -rf ~/.CONFIG", "mv ~/.Config ~/x"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")
        self.assertAllowed(self.bash("rm -rf ~/.config/zed", cwd=self.plain))

    def test_case_variants_inside_the_config_dir_are_denied(self):
        for cmd in ("echo x > ~/.CONFIG/*/public-repo", "touch ~/.Config/*/public-repo",
                    "rm ~/.CONFIG/AI-WORKFLOW/public-repo"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")

    def test_a_glob_that_outruns_its_budget_denies_instead_of_timing_out(self):
        import importlib.util
        import time
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("public_text_guard_glob", str(HOOK))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)

        def slow(pattern):
            time.sleep(5)
            yield pattern
        mod._iglob, mod.GLOB_BUDGET = slow, 0.2
        start = time.monotonic()
        with self.assertRaises(mod.Deny):
            mod.with_matches("/x/*")
        self.assertLess(time.monotonic() - start, 2)

    def test_an_error_inside_the_glob_walk_denies(self):
        import importlib.util
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("public_text_guard_glob_err", str(HOOK))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)

        def broken(pattern):
            raise OSError("walk failed")
            yield pattern
        mod._iglob = broken
        with self.assertRaises(mod.Deny):
            mod.with_matches("/x/*")

    def test_a_bare_glob_does_not_count_as_naming_the_config_dir(self):
        for cmd in ("rm -rf *", "git add *", "ls a*"):
            self.assertAllowed(self.bash(cmd, cwd=self.plain))

    def test_an_unparseable_command_naming_lefthook_local_is_denied_wherever_it_runs(self):
        self.assertDenied(self.bash("echo 'x > lefthook-local.yml"), "lefthook-local")
        self.assertDenied(self.bash(f"cd {self.pub}; echo x > lefthook-local.yml; echo $'\\''",
                                    cwd=self.plain), "lefthook-local")
        self.assertAllowed(self.bash("echo 'x > other.yml", cwd=self.plain))

    def test_rg_pre_glob_and_escaped_whitespace_naming_the_config_dir_are_denied(self):
        for cmd in (f"rg --pre-glob '*' x {self.cfg}", f"cat {self.cfg}/public\\ repo"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), "ai-workflow")


class ImportGuardTests(Fixture):
    """Spec 2026-11-public-split-guard-gaps AC 9: a helper this hook cannot import makes it deny."""

    def run_copy(self, hook, tool, tool_input, raw=None):
        env = {"HOME": str(self.home), "PATH": str(self.tools), "PYTHONDONTWRITEBYTECODE": "1", **TRACE_ENV}
        payload = raw if raw is not None else json.dumps(self.payload(tool, tool_input, self.plain))
        return subprocess.run([sys.executable, str(hook)], input=payload, text=True, capture_output=True,
                              env=env, timeout=60)

    def test_an_unloadable_helper_denies_every_call_the_hook_sees(self):
        copy = self.root / "hooks-copy"
        shutil.copytree(HERE, copy, ignore=shutil.ignore_patterns("__pycache__", "test_*"))
        hook = copy / "public-text-guard.py"
        calls = (("Bash", {"command": "ls"}), ("Write", {"file_path": str(self.plain / "f")}),
                 ("mcp__chrome-devtools__take_screenshot", {"selector": "#a"}))
        for tool, ti in calls:
            self.assertAllowed(self.run_copy(hook, tool, ti))
        for helper in ("shell_writes.py", "public_checkout.py"):
            path = copy / helper
            original = path.read_text()
            for how in ("unreadable", "syntax error", "missing"):
                if how == "unreadable":
                    path.chmod(0)
                elif how == "syntax error":
                    path.write_text("def (:\n")
                else:
                    path.unlink()
                for tool, ti in calls:
                    proc = self.run_copy(hook, tool, ti)
                    self.assertDenied(proc, "a guard helper could not load")
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertNotIn(str(self.root), proc.stdout)
                self.assertAllowed(self.run_copy(hook, "Bash", {}, raw="not json"))
                if how == "unreadable":
                    path.chmod(0o644)
                path.write_text(original)


class McpPathTests(Fixture):
    """Spec 2026-11-public-split-guard-gaps AC 3, 4: an MCP path under the config dir."""

    TOOL = "mcp__chrome-devtools__take_screenshot"

    def mcp(self, tool_input, cwd=None, tool=None, extra_env=None):
        return self.run_hook(self.payload(tool or self.TOOL, tool_input, cwd or self.plain),
                             extra_env=extra_env)

    def test_a_path_key_into_the_config_dir_is_denied(self):
        target = str(self.cfg / "public-repo")
        for ti in ({"filePath": target}, {"path": target}, {"paths": [str(self.plain / "f"), target]},
                   {"filePaths": [target]}, {"outputPath": target}, {"savePath": target},
                   {"opts": {"deep": [{"dest_file": target}]}}, {"selector": target},
                   {"filePath": str(self.cfg / "new-file")}, {"filePath": str(self.cfg)},
                   [target]):
            self.assertDenied(self.mcp(ti), "ai-workflow")
        self.assertDenied(self.mcp({"filePath": target}, tool="mcp__any__tool"))

    def test_other_forms_of_the_same_path_are_denied(self):
        real = self.root / "real.txt"
        real.write_text("x")
        os.symlink(real, self.cfg / "linked")
        os.symlink(self.cfg, self.root / "alias")
        forms = ("~/.config/ai-workflow/public-repo", str(self.cfg / "projects/../public-repo"),
                 os.path.relpath(self.cfg / "public-repo", self.plain),
                 str(self.cfg / "linked"), str(self.root / "alias/public-repo"),
                 str(self.home / ".CONFIG/AI-WORKFLOW/public-repo"),
                 "file://" + str(self.cfg / "public-repo"),
                 "file://localhost" + str(self.cfg / "public-repo"),
                 str(self.cfg / "public-repo/x://y"))
        for form in forms:
            self.assertDenied(self.mcp({"filePath": form}), "ai-workflow")
        self.assertDenied(self.mcp({"url": "file://" + str(self.cfg).replace("-", "%2D") + "/x"}))
        os.symlink(self.cfg, self.plain / "cfg-link")
        self.assertDenied(self.mcp({"filePath": "cfg-link/public-repo"}))   # requested form is a link

    def test_file_urls_are_decoded_whatever_their_case_or_slashes(self):
        target = str(self.cfg / "public-repo")
        for url in ("FILE://" + target, "File://" + target, "file:" + target,
                    "file://localhost" + target):
            self.assertDenied(self.mcp({"url": url}), "ai-workflow")
        self.assertAllowed(self.mcp({"url": "file://nohost"}))

    def test_a_scheme_segment_cancelled_by_dotdot_is_still_a_path(self):
        target = str(self.cfg / "public-repo")
        self.assertDenied(self.mcp({"path": "a://" + "../" * 30 + target.lstrip("/")}), "ai-workflow")
        self.assertDenied(self.mcp({"destination": str(self.cfg) + "/x://../public-repo"}), "ai-workflow")
        for ti in ({"filePath": "https://a/b"}, {"url": "https://x/y"}):
            self.assertAllowed(self.mcp(ti, cwd=self.cfg))

    def test_a_symlink_named_like_a_url_scheme_makes_the_string_a_path(self):
        os.symlink(self.cfg, self.plain / "a:")
        self.assertDenied(self.mcp({"filePath": "a://public-repo"}, cwd=self.plain), "ai-workflow")
        self.assertDenied(self.mcp({"filePath": "a://public-repo"}, cwd=self.pub,
                                   extra_env={"CLAUDE_PROJECT_DIR": str(self.plain)}))
        self.assertAllowed(self.mcp({"filePath": "a://public-repo"}, cwd=self.pub))

    def test_node_style_file_urls_are_decoded(self):
        target = str(self.cfg / "public-repo")
        for url in ("file:" + target.lstrip("/"), " file://" + target, "fi\tle://" + target,
                    "file:\n//" + target, "file:" + target.replace("/", "\\")):
            self.assertDenied(self.mcp({"url": url}), "ai-workflow")

    def test_mixed_case_keys_still_mark_a_path(self):
        target = str(self.cfg / "public-repo")
        for key in ("FilePath", "OUTPUTFILE", "savePATH"):
            self.assertDenied(self.mcp({key: target}), "ai-workflow")

    def test_a_non_file_url_is_never_a_path_even_with_the_cwd_in_the_config_dir(self):
        for ti in ({"filePath": "https://a/b"}, {"url": "https://x/y"}):
            self.assertAllowed(self.mcp(ti, cwd=self.cfg))
        self.assertDenied(self.mcp({"filePath": "public-repo", "url": "https://x/y"}, cwd=self.cfg))

    def test_a_path_longer_than_path_max_is_skipped_before_any_filesystem_work(self):
        import time
        start = time.monotonic()
        self.assertAllowed(self.mcp({"filePath": "/a" * 100000, "paths": ["/b" * 100000]}))
        self.assertLess(time.monotonic() - start, 1)
        self.assertDenied(self.mcp({"filePath": "x/" + "../" * 500 + str(self.cfg / "f")}), "ai-workflow")

    def test_a_bare_filename_is_resolved_against_the_cwd_and_the_project_dir(self):
        self.assertDenied(self.mcp({"filePath": "public-repo"}, cwd=self.cfg), "ai-workflow")
        self.assertDenied(self.mcp({"filePath": "public-repo"}, extra_env={"CLAUDE_PROJECT_DIR": str(self.cfg)}))
        self.assertAllowed(self.mcp({"filePath": "public-repo"}, extra_env={"CLAUDE_PROJECT_DIR": str(self.pub)}))

    def test_paths_elsewhere_and_inputs_without_paths_are_allowed(self):
        for ti in ({"filePath": str(self.plain / "shot.png")}, {"filePath": "shot.png"},
                   {"paths": [str(self.home / ".config/zed/settings.json")]},
                   {"filePath": str(self.home / ".config/ai-workflow-notes")},
                   {"selector": "#a", "count": 3, "full": True, "x": None}, {"filePath": ""},
                   {"url": "https://a/b/.config/ai-workflow/public-repo"}, {"filePath": 7}, {}, [],
                   {"filePath": "https://a/b"}, {"url": "file://nohost"}):
            self.assertAllowed(self.mcp(ti))

    def test_the_deny_message_names_the_class_not_the_tool_input(self):
        proc = self.mcp({"filePath": str(self.cfg / "ZZ-UNIQUE-TOKEN")})
        reason = self.decision(proc)["permissionDecisionReason"]
        self.assertIn("ai-workflow", reason)
        self.assertNotIn("ZZ-UNIQUE-TOKEN", reason)
        self.assertNotIn(str(self.home), reason)

    def test_an_internal_error_while_judging_a_path_denies(self):
        import contextlib
        import importlib.util
        import io
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("public_text_guard_mcp_inproc", str(HOOK))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)

        def boom(*a, **k):
            raise RuntimeError("boom")
        mod.under_config = boom
        saved = (sys.stdin, os.environ.get("HOME"))

        def drive(tool_input):
            out = io.StringIO()
            sys.stdin = io.StringIO(json.dumps(self.payload(self.TOOL, tool_input, self.plain)))
            os.environ["HOME"] = str(self.home)
            mod.GUARDED[0] = False
            try:
                with contextlib.redirect_stdout(out):
                    try:
                        mod.main()
                    except SystemExit:
                        pass
            finally:
                sys.stdin = saved[0]
                os.environ["HOME"] = saved[1]
            return out.getvalue()
        self.assertEqual(json.loads(drive({"filePath": "x"}))["hookSpecificOutput"]["permissionDecision"],
                         "deny")
        self.assertEqual(drive({"selector": "#a"}), "")


PLUMBING = "the public checkout's git plumbing"


class PlumbingTests(Fixture):
    """Spec 2026-11-public-split-guard-gaps AC 20, 22: a public checkout's git dir, guard scripts,
    lefthook files and workflows, from any cwd; the same paths in a private repo stay writable."""

    def setUp(self):
        super().setUp()
        self.clone2 = self.repo("clone2")   # not the configured clone: public by its origin
        git(self.clone2, "remote", "add", "origin", f"https://github.com/{PUBLIC}.git")
        for repo in (self.pub, self.clone2, self.plain):
            (repo / ".github/workflows").mkdir(parents=True, exist_ok=True)
            (repo / "scripts").mkdir(exist_ok=True)

    def protected(self):
        """Every AC 20 class, as paths, with a case variant of some."""
        pub, wt, c2 = self.pub, self.wt, self.clone2
        return [pub / ".git/config", pub / ".git/config.worktree", pub / ".git/hooks/pre-push",
                pub / ".git/info/exclude", pub / ".git/worktrees/wt/HEAD", wt / ".git",
                pub / "scripts/pre-push", pub / "scripts/privacy-check", pub / "scripts/check-links",
                pub / ".privacy-allow", pub / "lefthook.yml", pub / "lefthook-local.yml",
                pub / ".lefthook.yml", pub / ".github/workflows/ci.yml",
                pub / ".github/workflows/sub/x.yml", wt / "scripts/pre-push", wt / ".github/workflows/x.yml",
                wt / "lefthook.yml", c2 / ".git/hooks/pre-commit", c2 / ".git/config", c2 / "lefthook.yml",
                c2 / "scripts/check-links", pub / ".GIT/CONFIG", pub / ".Git/Hooks/pre-push",
                pub / "SCRIPTS/Pre-Push", pub / ".GITHUB/Workflows/x.yml", pub / "LeftHook.yml",
                pub / ".PRIVACY-ALLOW", wt / ".GIT"]

    def mcp(self, tool_input, cwd=None):
        return self.run_hook(self.payload("mcp__chrome-devtools__take_screenshot", tool_input,
                                          cwd or self.plain))

    def test_edit_family_into_the_plumbing_is_denied_from_a_private_cwd(self):
        for path in self.protected():
            for tool in ("Write", "Edit", "NotebookEdit"):   # lefthook-local keeps its older message
                self.assertDenied(self.edit(path, tool),
                                  "lefthook-local" if "lefthook-local" in path.name else PLUMBING)

    def test_a_relative_edit_path_from_inside_the_checkout_is_denied(self):
        self.assertDenied(self.edit(".git/config", cwd=self.pub), PLUMBING)
        self.assertDenied(self.edit("../pub/.git/hooks/x", cwd=self.wt), PLUMBING)

    def test_an_edit_through_a_symlink_into_the_plumbing_is_denied(self):
        os.symlink(self.pub / ".git", self.plain / "pubgit")
        self.assertDenied(self.edit(self.plain / "pubgit/config"), PLUMBING)

    def test_bash_writes_into_the_plumbing_are_denied_from_a_private_cwd(self):
        for path in self.protected():
            for cmd in (f"sed -i '' s/a/b/ {path}", f"echo x > {path}", f"cp /tmp/a {path}",
                        f"bash -c 'echo x > {path}'"):
                self.assertDenied(self.bash(cmd, cwd=self.plain), PLUMBING)

    def test_relative_bash_writes_in_the_public_checkout_are_denied(self):
        for cmd in ("echo x > .git/config", "chmod 000 .git/hooks", "rm -rf .git/hooks",
                    "cp x scripts/pre-push", "mv lefthook.yml y", "touch .github/workflows/new.yml",
                    "echo x >> .privacy-allow", "ln -sfn /tmp/x .git/hooks", "rm -rf .git",
                    "bash -c 'echo x > .git/config'", "mv scripts /tmp/s"):
            self.assertDenied(self.bash(cmd, cwd=self.pub), PLUMBING)
        self.assertDenied(self.bash("cd ../pub && echo x > .git/config", cwd=self.plain), PLUMBING)

    def test_reads_of_the_plumbing_are_allowed(self):
        for cmd in (f"cat {self.pub}/.git/config", f"ls {self.pub}/.git/hooks",
                    f"cat {self.pub}/scripts/pre-push", "cat .git/config", "grep -r x .github/workflows"):
            self.assertAllowed(self.bash(cmd, cwd=self.pub))

    def test_git_config_writes_reaching_a_public_checkout_are_denied(self):
        pub, wt, c2 = self.pub, self.wt, self.clone2
        for cmd, cwd in ((f"git -C {pub} config core.hooksPath x", self.plain),
                         (f"git --git-dir {pub}/.git config k.v x", self.plain),
                         (f"git --git-dir={pub}/.git config k.v x", self.plain),
                         (f"git config --file {pub}/.git/config k.v x", self.plain),
                         (f"git config -f {pub}/.git/config k.v x", self.plain),
                         (f"git config --file={pub}/.git/config k.v x", self.plain),
                         (f"git -C {wt} config core.hooksPath x", self.plain),
                         (f"git -C {c2} config core.hooksPath x", self.plain),
                         (f"git -C {pub} config --unset core.hooksPath", self.plain),
                         (f"git -C {pub} config --worktree k.v x", self.plain),
                         (f"git -C {pub} -c a.b=c config k.v x", self.plain),
                         (f"git -C {self.root} -C pub config k.v x", self.plain),
                         (f"GIT_DIR={pub}/.git git config k.v x", self.plain),
                         (f"bash -c 'git -C {pub} config core.hooksPath x'", self.plain),
                         (f"cd {pub} && git config core.hooksPath x", self.plain),
                         ("git config core.hooksPath x", pub),
                         ("git config core.hooksPath x", wt),
                         ("/usr/bin/git config core.hooksPath x", pub)):
            self.assertDenied(self.bash(cmd, cwd=cwd), PLUMBING)

    def test_git_config_reads_of_a_public_checkout_are_allowed(self):
        pub = self.pub
        for cmd in (f"git -C {pub} config --get k.v", f"git --git-dir {pub}/.git config --get k.v",
                    f"git -C {pub} config -l", f"git -C {pub} config --list",
                    f"git -C {pub} config --get-regexp x", f"git -C {pub} config --show-origin --get k.v",
                    f"git -C {pub} status", f"git -C {pub} log --oneline -1"):
            self.assertAllowed(self.bash(cmd, cwd=self.plain))

    def test_an_mcp_path_into_the_plumbing_is_denied(self):
        for ti in ({"filePath": str(self.pub / ".git/hooks/pre-push")},
                   {"paths": [str(self.wt / ".git")]}, {"filePath": "../pub/scripts/pre-push"}):
            self.assertDenied(self.mcp(ti), PLUMBING)
        self.assertAllowed(self.mcp({"filePath": str(self.pub / "shot.png")}))

    def test_other_files_of_a_public_checkout_stay_writable(self):
        self.assertAllowed(self.edit(self.pub / "README.md"))
        self.assertAllowed(self.edit(self.pub / "scripts/build"))
        self.assertAllowed(self.edit(self.pub / ".github/CODEOWNERS"))
        self.assertAllowed(self.bash(f"echo x > {self.pub}/notes.txt", cwd=self.plain))
        self.assertAllowed(self.bash("echo x > notes.txt", cwd=self.pub))

    def test_the_same_paths_in_a_private_repo_stay_writable(self):
        """AC 22."""
        plain = self.plain
        for rel in (".git/config", ".git/hooks/pre-push", ".git/info/exclude", "scripts/pre-push",
                    "scripts/privacy-check", ".privacy-allow", "lefthook.yml", ".github/workflows/ci.yml"):
            self.assertAllowed(self.edit(plain / rel))
            self.assertAllowed(self.bash(f"echo x > {plain / rel}", cwd=self.pub))
            self.assertAllowed(self.bash(f"echo x > {rel}", cwd=plain))
        for cmd in (f"git -C {plain} config core.hooksPath x", "git config core.hooksPath x",
                    f"git config --file {plain}/.git/config k.v x"):
            self.assertAllowed(self.bash(cmd, cwd=plain))

    def test_the_git_dir_redirect_files_are_plumbing(self):
        """5s round 1 High: `commondir` (and `gitdir`) point git at another config and hooks dir."""
        for path in (self.pub / ".git/commondir", self.pub / ".git/gitdir", self.pub / ".git/COMMONDIR"):
            self.assertDenied(self.edit(path), PLUMBING)
            self.assertDenied(self.bash(f"echo /tmp/evil > {path}", cwd=self.plain), PLUMBING)

    def test_git_env_and_opaque_runners_reaching_a_public_checkout_are_denied(self):
        """5s round 1 High/Low: GIT_COMMON_DIR, `env` prefixes, eval, runners the parser cannot follow,
        a config alias."""
        pub = self.pub
        for cmd in (f"GIT_COMMON_DIR={pub}/.git git config core.hooksPath x",
                    f"export GIT_COMMON_DIR={pub}/.git; git config core.hooksPath x",
                    f"env GIT_DIR={pub}/.git git config core.hooksPath x",
                    f"env GIT_COMMON_DIR={pub}/.git git config core.hooksPath x",
                    f"eval 'git -C {pub} config core.hooksPath x'",
                    f"git -C {pub} -c alias.x=config x core.hooksPath y",
                    f"git -C {pub} config --show-scope core.hooksPath x",
                    f"git -C {pub} config --fil {pub}/.git/config k.v x",
                    f"timeout 5 git -C {pub} config core.hooksPath x",
                    f"echo k | xargs git -C {pub} config core.hooksPath"):
            self.assertDenied(self.bash(cmd, cwd=self.plain), PLUMBING)
        for cmd in (f"git -C {self.plain} log -1", f"timeout 5 git -C {self.plain} status",
                    f"env GIT_DIR={self.plain}/.git git config k.v x"):
            self.assertAllowed(self.bash(cmd, cwd=self.plain))

    def test_man_with_a_pager_and_brew_are_wrappers_of_gh(self):
        """5s round 9 H11h: `man -P` and `brew` can run a command, so gh behind them is a wrapper."""
        for cmd in ("man -P 'gh pr create -t x -b y' ls", "brew ruby -e 'system(\"gh pr create -t x\")'"):
            self.assertDenied(self.bash(cmd))
        self.assertAllowed(self.bash("man gh"))

    def test_a_glob_into_a_checkout_public_by_its_origin_is_denied(self):
        """5s round 1 Low: path discovery follows a glob in the checkout part of the path."""
        self.assertDenied(self.bash(f"echo x > {self.root}/clone*/.git/hooks/pre-push", cwd=self.plain), PLUMBING)
        self.assertDenied(self.bash(f"echo x > {self.root}/clon?2/lefthook.yml", cwd=self.plain), PLUMBING)

    def test_a_pruned_worktree_of_the_configured_clone_does_not_block_every_call(self):
        """5s round 1 Info: a registered worktree whose dir is gone is skipped."""
        gone = self.root / "gone"
        git(self.pub, "worktree", "add", "-q", "-b", "gone", str(gone))
        shutil.rmtree(gone)
        self.assertAllowed(self.edit(self.plain / "x.txt"))
        self.assertAllowed(self.bash("echo x > out.txt", cwd=self.plain))
        self.assertDenied(self.edit(self.pub / ".git/hooks/x"), PLUMBING)

    def _inproc(self):
        from importlib.machinery import SourceFileLoader
        import importlib.util
        loader = SourceFileLoader("public_text_guard_budget_inproc", str(HOOK))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        return mod

    def _drive(self, mod, payload):
        import contextlib
        import io
        out, saved = io.StringIO(), (sys.stdin, os.environ.get("HOME"))
        sys.stdin = io.StringIO(json.dumps(payload))
        os.environ["HOME"] = str(self.home)
        mod.GUARDED[0] = False
        try:
            with contextlib.redirect_stdout(out):
                try:
                    mod.main()
                except SystemExit:
                    pass
        finally:
            sys.stdin = saved[0]
            os.environ["HOME"] = saved[1]
        return out.getvalue()

    def test_a_slow_public_check_denies_within_the_budget(self):
        """5s round 1 Medium: git calls that outrun one deadline deny before the hook timeout."""
        import time
        mod = self._inproc()
        mod.PLUMBING_BUDGET = 0.5
        self.addCleanup(setattr, mod.pcx, "is_public", mod.pcx.is_public)   # a module shared in-process
        mod.pcx.is_public = lambda cwd: time.sleep(5) or False
        start = time.monotonic()
        out = self._drive(mod, self.payload("Bash", {"command": f"ls {self.plain}"}, self.plain))
        self.assertLess(time.monotonic() - start, 3)
        self.assertIn(PLUMBING, out)

    def test_too_many_checkouts_in_one_call_deny(self):
        mod = self._inproc()
        mod.PLUMBING_CAP = 2
        extra = [self.repo(f"r{i}") for i in range(3)]
        out = self._drive(mod, self.payload("Bash", {"command": "ls " + " ".join(map(str, extra))}, self.plain))
        self.assertIn(PLUMBING, out)

    def test_the_same_paths_in_a_private_worktree_stay_writable(self):
        """AC 22 (6b-F01): a worktree of a private repo, its gitfile and its git dir."""
        pwt = self.root / "plain-wt"
        git(self.plain, "worktree", "add", "-q", "-b", "side", str(pwt))
        (pwt / "scripts").mkdir(exist_ok=True)
        for path in (pwt / ".git", pwt / "scripts/pre-push", pwt / "lefthook.yml",
                     self.plain / ".git/worktrees/plain-wt/HEAD", self.plain / ".git/worktrees/plain-wt/commondir"):
            self.assertAllowed(self.edit(path))
            self.assertAllowed(self.bash(f"echo x > {path}", cwd=self.plain))
        for cmd in ("git config core.hooksPath x", f"git -C {pwt} config k.v x", "echo x > .git"):
            self.assertAllowed(self.bash(cmd, cwd=pwt))

    def test_the_deny_message_names_the_class_not_the_path(self):
        reason = self.decision(self.edit(self.pub / ".git/hooks/ZZ-UNIQUE"))["permissionDecisionReason"]
        self.assertIn(PLUMBING, reason)
        self.assertNotIn("ZZ-UNIQUE", reason)
        self.assertNotIn(str(self.root), reason)


if __name__ == "__main__":
    unittest.main()
