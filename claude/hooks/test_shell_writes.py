#!/usr/bin/env python3
"""Tests for shell_writes.py: the tokenizer and segment model moved out of public-text-guard.py, the
MCP path walk both guards share, and what the guards ask of them (write_targets, names, rule).

Run: python3 claude/hooks/test_shell_writes.py

Spec 2026-11-public-split-guard-gaps §3 (the Bash rule) and AC 2, 4 (MCP paths). Every path is under
a temporary directory; nothing here reads the real home.
"""
import os
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shell_writes as sw  # noqa: E402


class TempDir(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = os.path.realpath(self._td.name)
        self.work = os.path.join(self.root, "work")
        os.makedirs(self.work)


class MovedTokenizerTests(unittest.TestCase):
    """The tokenizer and segment model keep their behavior when they move."""

    def test_a_word_internal_hash_is_literal_and_a_word_start_hash_is_a_comment(self):
        segs, _ = sw.parse("echo x#; rm f # tail")
        self.assertEqual([tokens for tokens, _ in segs], [["echo", "x#"], ["rm", "f"]])
        self.assertEqual(sw.strip_comments("echo ok # rm f\nls"), "echo ok \nls")

    def test_segments_carry_env_words_redirects_and_the_cwd_after_a_cd(self):
        segs, seen, cwd, main, unresolved = sw.build_segments("cd sub && FOO=1 env cat a > out", "/w")
        self.assertEqual(cwd, "/w/sub")
        self.assertEqual(main, 1)
        self.assertFalse(unresolved)
        seg = segs[1]
        self.assertEqual((seg.env, seg.words, seg.redirs, seg.head), ({"FOO": "1"}, ["env", "cat", "a"],
                                                                      [(">", "out")], "cat"))
        self.assertEqual(seg.cwd, "/w/sub")

    def test_plain_read_is_a_bare_read_head_without_exec_options_or_output_redirects(self):
        def plain(cmd):
            return sw.plain_read(sw.build_segments(cmd, "/w")[0][0])
        for cmd in ("cat x", "ls -la", "find x -name y", "rg x y", "grep -r x ."):
            self.assertTrue(plain(cmd), cmd)
        for cmd in ("cat x > y", "rg --pre=rm x y", "rg --pre-glob '*' x", "find x -delete",
                    "find x -exec rm {} +", "PATH=/tmp cat x", "/bin/cat x", "env cat x", "rm x"):
            self.assertFalse(plain(cmd), cmd)

    def test_stderr_and_dev_null_redirects_and_sort_uniq_filters_are_plain_reads(self):
        def plain(cmd):
            return sw.plain_read(sw.build_segments(cmd, "/w")[0][0])
        for cmd in ("ls x 2>&1", "grep x y 2>/dev/null", "cat x >/dev/null", "cat x >&2", "sort -rn",
                    "sort -u x", "sort -k2 -t, x", "uniq -c", "uniq x"):
            self.assertTrue(plain(cmd), cmd)
        for cmd in ("ls x 2> log", "cat x &> log", "cat x >> /dev/null2", "sort -o y x", "sort -uo y x",
                    "sort --output=y x", "sort --output y x", "sort --compress-program=sh x", "uniq x y",
                    "uniq - y", "uniq -c x y", "sort --out=y x", "sort --outp y x", "sort --o y x",
                    "sort --compress=sh x", "sort --c=sh x", "uniq -- x -y", "uniq -- - -z",
                    "cat x &>2", "cat x &>>2", "uniq x -/../y", "uniq -c x -y", "uniq -- x y", "sort -T d x", "sort -uT d x", "sort --temp=d x"):
            self.assertFalse(plain(cmd), cmd)

    def test_an_empty_quoted_word_is_a_word_not_a_separator(self):
        segs = sw.build_segments('grep -c "" /p/a', "/w")[0]
        self.assertEqual([s.words for s in segs], [["grep", "-c", "", "/p/a"]])


class McpWalkTests(TempDir):
    """The MCP path walk (AC 2, 4), moved here from the two guards; plus a scheme-named symlink."""

    def test_keyed_strings_slash_strings_and_file_urls_are_paths(self):
        inside = os.path.join(self.root, "a b", "x.png")
        url = "file://" + urllib.parse.quote(inside)
        got = sw.mcp_paths({"filePath": "shot.png", "opts": {"deep": [{"dest_file": "d.png"}]},
                            "selector": "/x/y", "url": url, "n": 3, "plain": "word"}, [self.work])
        self.assertEqual(sorted(got), sorted(["shot.png", "d.png", "/x/y", inside]))

    def test_a_real_url_is_not_a_path_but_a_dotdot_cancelled_scheme_is(self):
        self.assertEqual(sw.mcp_paths({"filePath": "https://a/b", "url": "https://x/y"}, [self.work]), [])
        self.assertEqual(sw.mcp_paths({"path": "a://../x"}, [self.work]), ["a://../x"])

    def test_a_symlink_named_like_the_scheme_makes_the_string_a_path(self):
        os.symlink(self.root, os.path.join(self.work, "a:"))
        self.assertEqual(sw.mcp_paths({"filePath": "a://x/y"}, [self.work]), ["a://x/y"])
        self.assertEqual(sw.mcp_paths({"filePath": "a://x/y"}, [os.path.join(self.root, "other")]), [])
        self.assertEqual(sw.mcp_paths({"filePath": "b://x/y"}, [self.work]), [])   # only `a:` exists

    def test_a_plain_entry_named_like_the_scheme_counts_too(self):
        os.mkdir(os.path.join(self.work, "https:"))
        self.assertEqual(sw.mcp_paths({"filePath": "https://a/b"}, [self.work]), ["https://a/b"])

    def test_forms_give_the_requested_and_the_resolved_path_against_each_base(self):
        other = os.path.join(self.root, "proj")
        os.makedirs(other)
        os.symlink(self.work, os.path.join(other, "link"))
        forms = list(sw.mcp_forms({"filePath": "link/x"}, other, other))
        self.assertEqual(forms, [(os.path.join(other, "link", "x"), os.path.join(self.work, "x"))])
        forms = list(sw.mcp_forms({"filePath": "x"}, self.work, other))
        self.assertEqual(forms, [(os.path.join(self.work, "x"),) * 2, (os.path.join(other, "x"),) * 2])

    def test_a_string_over_path_max_is_skipped_before_any_filesystem_work(self):
        self.assertEqual(list(sw.mcp_forms({"filePath": "/a" * 100000}, self.work)), [])

    def test_a_symlink_named_like_the_scheme_is_followed_by_forms(self):
        target = os.path.join(self.root, "secret")
        os.makedirs(target)
        os.symlink(self.root, os.path.join(self.work, "a:"))
        forms = list(sw.mcp_forms({"filePath": "a://secret/f"}, self.work))
        self.assertEqual([resolved for _, resolved in forms], [os.path.join(target, "f")])


class WithHome(TempDir):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.root, "home")
        os.makedirs(os.path.join(self.home, ".claude"))
        saved = os.environ.get("HOME")
        os.environ["HOME"] = self.home
        self.addCleanup(lambda: os.environ.__setitem__("HOME", saved) if saved is not None
                        else os.environ.pop("HOME", None))


class WriteTargetsTests(WithHome):
    """`write_targets(command, cwd)`: the paths a command writes, as absolute strings."""

    def targets(self, command):
        return sw.write_targets(command, self.work)

    def w(self, *names):
        return [os.path.join(self.work, n) for n in names]

    def test_output_redirects_are_targets_and_input_redirects_and_fd_dups_are_not(self):
        for cmd in ("echo x > a", "echo x >> a", "echo x >a", "echo x 2> a", "echo x &> a", "echo x >| a"):
            self.assertEqual(self.targets(cmd), self.w("a"), cmd)
        self.assertEqual(self.targets("cat < a"), [])
        self.assertEqual(self.targets("cmd > a 2>&1"), self.w("a"))

    def test_every_operand_of_the_plain_writers_is_a_target(self):
        self.assertEqual(self.targets("rm -rf a b"), self.w("a", "b"))
        self.assertEqual(self.targets("touch a"), self.w("a"))
        self.assertEqual(self.targets("unlink a"), self.w("a"))
        self.assertEqual(self.targets("tee -a a b"), self.w("a", "b"))

    def test_chmod_and_chflags_skip_the_mode_operand(self):
        self.assertEqual(self.targets("chmod 000 a"), self.w("a"))
        self.assertEqual(self.targets("chmod -R u+w a b"), self.w("a", "b"))
        self.assertEqual(self.targets("chflags nouchg a"), self.w("a"))

    def test_mv_gives_sources_and_destination(self):
        self.assertEqual(self.targets("mv a b"), self.w("a", "b"))
        self.assertEqual(self.targets("mv -f a b c"), self.w("a", "b", "c"))

    def test_cp_and_ln_give_the_destination_only(self):
        self.assertEqual(self.targets("cp ~/.claude/hooks /tmp/x"), ["/tmp/x"])
        self.assertEqual(self.targets("cp -r a b"), self.w("b"))
        self.assertEqual(self.targets("ln -s src dst"), self.w("dst"))
        self.assertEqual(self.targets("ln -sfn a b"), self.w("b"))
        self.assertEqual(self.targets("cp -t dir a b"), self.w("dir"))
        self.assertEqual(self.targets("cp --target-directory=dir a"), self.w("dir"))
        self.assertEqual(self.targets("cp --target-directory dir a"), self.w("dir"))
        self.assertEqual(self.targets("ln -s -t dir a"), self.w("dir"))

    def test_a_single_ln_operand_links_its_basename_into_the_cwd(self):
        self.assertEqual(self.targets("ln -s ~/.claude/hooks"), self.w("hooks"))
        self.assertEqual(self.targets("cp only"), [])

    def test_reads_and_other_commands_have_no_target(self):
        for cmd in ("cat x", "ls -la a", "grep x a", "git status", "echo hi"):
            self.assertEqual(self.targets(cmd), [], cmd)

    def test_cd_moves_the_cwd_of_the_segments_after_it(self):
        self.assertEqual(self.targets("cd sub && rm x"), [os.path.join(self.work, "sub", "x")])
        self.assertEqual(self.targets("rm y && cd sub; rm x"), self.w("y") + [os.path.join(self.work, "sub", "x")])

    def test_home_forms_expand_and_globs_stay_as_written(self):
        want = os.path.join(self.home, ".claude", "x")
        for token in ("~/.claude/x", "$HOME/.claude/x", "${HOME}/.claude/x"):
            self.assertEqual(self.targets(f"rm {token}"), [want], token)
        self.assertEqual(self.targets("rm ~/.claude/*"), [os.path.join(self.home, ".claude", "*")])
        self.assertEqual(self.targets("rm hook?"), self.w("hook?"))

    def test_an_operand_with_an_unexpandable_variable_is_skipped(self):
        self.assertEqual(self.targets('rm "$PWD/.claude/settings.local.json" b'), self.w("b"))
        self.assertEqual(self.targets("echo x > $OUT"), [])

    def test_wrappers_and_env_prefixes_do_not_hide_the_writer(self):
        self.assertEqual(self.targets("env rm x"), self.w("x"))
        self.assertEqual(self.targets("FOO=1 nohup rm x"), self.w("x"))
        self.assertEqual(self.targets("a; b | rm x"), self.w("x"))

    def test_a_command_it_cannot_tokenize_has_no_targets_and_never_raises(self):
        self.assertEqual(self.targets("echo 'unterminated > a"), [])


class Classes(WithHome):
    """Protected classes like the guards build them: a settings file wherever it lives (a path tail),
    the files behind the `~/.claude` links (roots), the links themselves (roots)."""
    SETTINGS = "a settings file"
    HOOKS = "a guard hook file"
    LINKS = "a link"

    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.work, ".claude"))
        self.local = os.path.join(self.work, ".claude", "settings.local.json")
        self.main_hooks = os.path.join(self.root, "main", "claude", "hooks")
        os.makedirs(self.main_hooks)
        self.link = os.path.join(self.home, ".claude", "hooks")
        os.symlink(self.main_hooks, self.link)
        os.makedirs(os.path.join(self.home, ".claude", "agents"))
        self.protected = [
            sw.Protected(self.SETTINGS, tails=((".claude", "settings.local.json"),),
                         names=("settings.local.json",)),
            sw.Protected(self.HOOKS, roots=[self.main_hooks], names=[self.main_hooks]),
            sw.Protected(self.LINKS, roots=[self.link, os.path.join(self.home, ".claude", "agents")]),
        ]

    def names(self, command, cwd=None):
        return sw.names(command, cwd or self.work, self.protected)

    def labels(self, command, cwd=None):
        return sorted({label for label, _ in self.names(command, cwd)})

    def rule(self, command, cwd=None):
        return sw.rule(command, cwd or self.work, self.protected)


class ProtectedTests(Classes):
    def test_a_tail_matches_the_last_components_in_any_case(self):
        p = self.protected[0]
        self.assertTrue(p.hits(self.local))
        self.assertTrue(p.hits("/x/.CLAUDE/Settings.Local.JSON"))
        self.assertFalse(p.hits("/x/claude/settings.local.json"))
        self.assertFalse(p.hits("/x/.claude/settings.local.json.bak"))

    def test_a_root_matches_itself_everything_under_it_and_a_symlinked_ancestor(self):
        p = self.protected[1]
        self.assertTrue(p.hits(self.main_hooks))
        self.assertTrue(p.hits(os.path.join(self.main_hooks, "new", "x.py")))
        self.assertTrue(p.hits(os.path.join(self.link, "x.py")))
        self.assertFalse(p.hits(os.path.join(self.root, "main", "claude", "hooks-old", "x.py")))


class NamesTests(Classes):
    def test_an_operand_naming_a_protected_path_names_its_class_with_the_segment(self):
        hits = self.names(f"rm {self.local}")
        self.assertEqual([(label, seg.head) for label, seg in hits], [(self.SETTINGS, "rm")])
        self.assertEqual(self.names(f"echo x > {self.local}")[0][1].redirs, [(">", self.local)])

    def test_home_forms_dotdot_case_symlinks_and_relative_names_all_name_it(self):
        os.symlink(os.path.join(self.work, ".claude"), os.path.join(self.root, "alias"))
        for cmd in ("rm ~/../work/.claude/settings.local.json".replace("~/..", self.root),
                    f"rm {self.work}/.claude/../.claude/settings.local.json",
                    f"rm {self.work}/.CLAUDE/SETTINGS.LOCAL.JSON", f"rm {self.root}/alias/settings.local.json",
                    "rm .claude/settings.local.json", "rm ./.claude//settings.local.json",
                    f"cd {self.work}/.claude && rm settings.local.json"):
            self.assertEqual(self.labels(cmd), [self.SETTINGS], cmd)
        self.assertEqual(self.labels("rm settings.local.json", cwd=os.path.join(self.work, ".claude")),
                         [self.SETTINGS])

    def test_a_link_path_and_what_is_behind_it_name_their_classes(self):
        self.assertEqual(self.labels(f"chmod 000 {self.link}/x.py"), [self.HOOKS, self.LINKS])
        self.assertEqual(self.labels("chmod 000 ~/.claude/hooks/x.py"), [self.HOOKS, self.LINKS])
        self.assertEqual(self.labels(f"cat {self.main_hooks}/x.py"), [self.HOOKS, self.LINKS])  # same inode
        self.assertEqual(self.labels("rm -rf $HOME/.claude/agents"), [self.LINKS])
        self.assertEqual(self.labels("rm -rf ${HOME}/.claude/agents/x"), [self.LINKS])

    def test_globs_that_cover_a_protected_path_or_sit_under_a_root_name_it(self):
        # The glob also matches the `hooks` link on disk, which resolves into the hook-file root.
        self.assertEqual(self.labels("rm ~/.claude/*"), [self.HOOKS, self.LINKS, self.SETTINGS])
        self.assertEqual(self.labels("rm -rf ~/.claude/hook?"), [self.HOOKS, self.LINKS])
        self.assertIn(self.LINKS, self.labels("rm ~/.CLAUDE/h*"))   # a case-insensitive disk also finds the file
        self.assertEqual(self.labels("rm .claude/settings.local.*"), [self.SETTINGS])
        self.assertEqual(self.labels("rm .claude/*"), [self.SETTINGS])
        self.assertEqual(self.labels("rm */settings.local.json"), [self.SETTINGS])
        self.assertEqual(self.labels(f"rm {self.main_hooks}/*.py"), [self.HOOKS])
        self.assertEqual(self.labels("rm *", cwd=os.path.join(self.work, ".claude")), [self.SETTINGS])

    def test_an_unexpandable_operand_holding_a_protected_name_names_the_class(self):
        self.assertEqual(self.labels('cat "$PWD/.claude/settings.local.json"'), [self.SETTINGS])
        self.assertEqual(self.labels('rm "${DIR}"/settings.local.json'), [self.SETTINGS])
        self.assertEqual(self.labels('FILE=settings.local.json; rm "$FILE"'), [self.SETTINGS])

    def test_nothing_protected_is_named_by_unrelated_commands(self):
        for cmd in ("rm other", "cat x", "ls ~/.claude", "rm ~/.claude/skills", f"rm {self.work}/.claude/x",
                    "rm *", "echo ok # rm .claude/settings.local.json", "git status"):
            self.assertEqual(self.names(cmd), [], cmd)

    def test_a_name_with_no_matching_segment_is_a_raw_hit(self):
        self.assertEqual(self.names(f"echo 'unterminated; rm {self.local}"), [(self.SETTINGS, None)])
        self.assertEqual(self.names("echo 'unterminated; rm other"), [])
        self.assertEqual(self.names("echo $'\\'' # ; rm settings.local.json"), [(self.SETTINGS, None)])


class DirFixture(WithHome):
    PROJECT = "project settings"
    FILES = "a guard file"

    def setUp(self):
        super().setUp()
        self.dot = os.path.join(self.work, ".claude")
        os.makedirs(self.dot)
        open(os.path.join(self.dot, "settings.json"), "w").close()
        self.main = os.path.join(self.root, "main", "claude")
        os.makedirs(os.path.join(self.main, "hooks"))
        open(os.path.join(self.main, "CLAUDE.md"), "w").close()
        open(os.path.join(self.main, "hooks", "x.py"), "w").close()
        os.symlink(os.path.join(self.main, "CLAUDE.md"), os.path.join(self.home, ".claude", "CLAUDE.md"))
        os.symlink(os.path.join(self.main, "hooks"), os.path.join(self.home, ".claude", "hooks"))
        self.protected = [
            sw.Protected(self.PROJECT, tails=((".claude", "settings.json"),), names=(".claude/settings.json",)),
            sw.Protected(self.FILES, roots=[os.path.join(self.main, "CLAUDE.md"), os.path.join(self.main, "hooks")]),
        ]

    def labels(self, command, cwd=None):
        return sorted({label for label, _ in sw.names(command, cwd or self.work, self.protected)})


class DirectoryDestinationTests(DirFixture):
    """A cp, mv or ln whose destination is a directory writes dest/basename(source)."""

    def test_a_directory_destination_takes_the_basename_of_each_source(self):
        for cmd in ("cp /x/settings.json .claude/", "cp -t .claude /x/settings.json",
                    "cp --target-directory=.claude /x/settings.json", "mv /x/settings.json .claude",
                    "ln -s /x/settings.json .claude/", "cp /x/a /x/settings.json .claude/",
                    "cp /x/settings.json newdir/.claude/", f"cp /x/settings.json {self.dot}"):
            self.assertEqual(self.labels(cmd), [self.PROJECT], cmd)

    def test_the_same_holds_for_a_root_that_is_a_file_or_holds_one(self):
        for cmd in (f"cp /tmp/CLAUDE.md {self.main}/", f"mv /tmp/CLAUDE.md {self.main}", "cp /tmp/CLAUDE.md ~/.claude/",
                    "cp -t ~/.claude /tmp/CLAUDE.md", f"cp /tmp/x.py {self.main}/hooks/",
                    "ln -s /tmp/x.py ~/.claude/hooks/"):
            self.assertEqual(self.labels(cmd), [self.FILES], cmd)

    def test_other_names_files_and_directories_elsewhere_are_not_named(self):
        for cmd in ("cp /x/other.json .claude/", "cp /x/settings.json /tmp/", "cp /x/settings.json .claude/other.json",
                    "cp /x/settings.json plain-file", "cp /tmp/other.md ~/.claude/", "ln -s /x/settings.json"):
            self.assertEqual(self.labels(cmd), [], cmd)

    def test_the_rule_denies_a_directory_destination_and_allows_a_read_of_the_directory(self):
        self.assertEqual(sw.rule("cp /x/settings.json .claude/", self.work, self.protected), self.PROJECT)
        self.assertIsNone(sw.rule("ls .claude/", self.work, self.protected))


class GlobDestinationTests(DirFixture):
    """A cp, mv or ln into a directory named by a glob: every matching directory is judged."""

    def test_a_glob_destination_takes_the_basename_of_each_source_in_each_match(self):
        for cmd in ("cp /x/settings.json .c*/", "cp /x/settings.json .claud?", "mv /x/settings.json .c*",
                    "cp -t .c* /x/settings.json", "ln -s /x/settings.json .[c]laude/", "cp /x/a /x/settings.json .c*/"):
            self.assertEqual(self.labels(cmd), [self.PROJECT], cmd)
        for cmd in ("cp /tmp/CLAUDE.md ~/.cl*/", f"cp /tmp/CLAUDE.md {self.main[:-1]}*", "cp -t ~/.c* /tmp/CLAUDE.md"):
            self.assertEqual(self.labels(cmd), [self.FILES], cmd)

    def test_a_glob_destination_matching_nothing_protected_is_not_named(self):
        for cmd in ("cp /x/other.json .c*/", "cp /x/settings.json zz*/", "cp /x/settings.json .nomatch*"):
            self.assertEqual(self.labels(cmd), [], cmd)

    def test_a_glob_destination_that_outruns_its_budget_is_a_hit(self):
        import time
        real = (sw._iglob, sw.GLOB_BUDGET)

        def slow(pattern):
            time.sleep(5)
            yield pattern
        try:
            sw._iglob, sw.GLOB_BUDGET = slow, 0.2
            self.assertEqual(self.labels("cp /x/other.json /nowhere*/"), [self.FILES, self.PROJECT])
        finally:
            sw._iglob, sw.GLOB_BUDGET = real


class BraceExpansionTests(DirFixture):
    """`{a,b}` groups: each word is also judged with its groups replaced by `*`."""
    LOCAL = "local settings"

    def setUp(self):
        super().setUp()
        self.protected.append(sw.Protected(self.LOCAL, tails=((".claude", "settings.local.json"),)))

    def test_brace_groups_cannot_hide_a_protected_path(self):
        self.assertEqual(self.labels("tee .claude/settings.{json,x}"), [self.LOCAL, self.PROJECT])   # settings.* covers both
        self.assertEqual(self.labels("tee .claude/settings.local.{json,x}"), [self.LOCAL])
        self.assertEqual(self.labels("tee ~/.claude/{hooks,x}/x.py"), [self.FILES])
        self.assertEqual(self.labels("rm .claude/{a,{settings.json,b}}"), [self.LOCAL, self.PROJECT])
        self.assertEqual(self.labels("cp x {.claude,y}/settings.json"), [self.PROJECT])

    def test_brace_groups_elsewhere_are_not_named(self):
        for cmd in ("tee out.{txt,log}", "rm {a,b}/c", "cp x .claude/other.{json,x}", "echo {1,2}"):
            self.assertEqual(self.labels(cmd), [], cmd)

    def test_a_source_glob_or_brace_group_makes_each_child_a_pattern_judged_against_the_names(self):
        for cmd in ("cp evil/s*.json .claude/", "cp evil/settings.jso? .claude", "cp evil/settings.{json,x} .claude/",
                    "mv evil/s* .claude/", "cp -t .claude evil/s*.json", "ln -s evil/settings.js* .claude/"):
            self.assertIn(self.PROJECT, self.labels(cmd), cmd)
        for cmd in ("cp evil/settings.local.jso? .claude", "cp evil/settings.local.{json,x} .claude/", "mv evil/*.local.* .claude"):
            self.assertIn(self.LOCAL, self.labels(cmd), cmd)
        for cmd in ("cp evil/o*.json .claude/", "cp evil/s*.json elsewhere/", "cp evil/*.md ~/.claude/"):
            self.assertEqual(self.labels(cmd), [], cmd)

    def test_a_brace_group_in_the_destination_is_starred_before_the_glob_branch(self):
        for cmd in ("cp settings.json .{claude,x}/", "cp -t .{claude,x} settings.json", "mv settings.json .{claude,x}",
                    "cp evil/s*.json .{claude,x}/"):
            self.assertIn(self.PROJECT, self.labels(cmd), cmd)
        self.assertEqual(self.labels("cp settings.json {zz,yy}/"), [])

    def test_the_rule_denies_a_write_through_a_brace_group(self):
        self.assertEqual(sw.rule("tee .claude/settings.{json,x}", self.work, self.protected), self.PROJECT)


class UnresolvedCdTests(DirFixture):
    """A write after a `cd` the guard cannot follow is denied (owner, Low 6); so is a `${...}` word
    whose path holds a protected name."""

    def rule(self, command):
        return sw.rule(command, self.work, self.protected)

    def test_a_write_after_an_unresolvable_cd_is_denied(self):
        for cmd in ('cd "$D"; cp e x.py', "cd .c*; cp e .", 'cd $(pwd)/.claude && tee settings.json',
                    "cd -; rm x", 'cd "$D" && echo x > out', "CDPATH=/tmp cd sub; mv a b", "cd ~other; touch f"):
            self.assertEqual(self.rule(cmd), self.PROJECT, cmd)

    def test_a_cd_with_two_operands_is_lost(self):
        for cmd in ("cd sub .claude && echo x > settings.json", "pushd sub .claude; tee out"):
            self.assertEqual(self.rule(cmd), self.PROJECT, cmd)
        self.assertIsNone(self.rule("cd sub && ls"))

    def test_a_cdpath_assignment_loses_every_later_cd(self):
        for cmd in ("export CDPATH=~/.claude; cd hooks; echo x > x.py", "CDPATH=~/.claude; cd hooks; echo x > x.py",
                    "export CDPATH=/tmp && cd hooks && cp a b", "CDPATH=/x cd hooks; rm y"):
            self.assertEqual(self.rule(cmd), self.PROJECT, cmd)
        self.assertIsNone(self.rule("cd hooks; cp a b"))
        self.assertIsNone(self.rule("export CDPATH=/tmp; ls"))

    def test_fd_duplications_and_dev_null_are_not_writes_after_a_lost_cd(self):
        for cmd in ('cd $X && pytest 2>&1 | tail', "cd $X && cmd >/dev/null", "cd $X; cmd >&2", "cd $X; cmd 2>/dev/null",
                    "cd $X; cmd > /dev/null 2>&1", "cd $X; cmd &>/dev/null"):
            self.assertIsNone(self.rule(cmd), cmd)
        for cmd in ("cd $X && cmd > out.txt", "cd $X && cmd 2>err.log", "cd $X; cmd >> log", "cd $X; cmd >&file",
                    "cd $X; cmd 2>&1 > out.txt"):
            self.assertEqual(self.rule(cmd), self.PROJECT, cmd)

    def test_reads_and_resolved_cds_are_untouched(self):
        for cmd in ('cd "$D"; ls', 'cd "$D" && git status', "cd sub; cp a b", f"cd {self.dot} && ls", "cp a b",
                    'cd "$D"; cat x | wc -l'):
            self.assertIsNone(self.rule(cmd), cmd)

    def test_a_dollar_brace_word_with_a_protected_component_is_named(self):
        self.assertEqual(self.rule("cp e ${HOME:-x}/.claude/hooks/x.py"), self.FILES)
        self.assertEqual(self.rule('cp e "${D:-.}"/settings.json'), self.PROJECT)
        self.assertIsNone(self.rule("cp e ${D:-x}/other.txt"))


class GlobExpansionTests(DirFixture):
    """A glob is expanded on disk, with a budget, and every match is judged."""

    def test_globs_that_only_match_on_disk_are_named(self):
        for cmd in ("cp x .c*/s*.json", "cp x .c*/settings.js?n", "rm .c*/s*", "touch .[c]laude/settings.json"):
            self.assertEqual(self.labels(cmd), [self.PROJECT], cmd)
        for cmd in ("chmod 000 ~/.claude/ho*", "rm ~/.claude/ho*/x.py", "cp y ~/.claude/hook?/x.py",
                    "rm ~/.claude/C*", f"rm {self.main}/ho*/*.py"):
            self.assertEqual(self.labels(cmd), [self.FILES], cmd)

    def test_globs_that_match_nothing_protected_are_not_named(self):
        for cmd in ("cp x .c*/nothing*", "rm */*", "rm /x*/*", "rm ~/.claude/zz*/x.py", "ls .c*"):
            self.assertEqual(self.labels(cmd), [], cmd)

    def test_a_glob_that_outruns_its_budget_or_fails_names_every_class(self):
        import time
        real = (sw._iglob, sw.GLOB_BUDGET)

        def slow(pattern):
            time.sleep(5)
            yield pattern

        def broken(pattern):
            raise OSError("walk failed")
            yield pattern
        try:
            sw._iglob, sw.GLOB_BUDGET = slow, 0.2
            start = time.monotonic()
            self.assertEqual(self.labels("cp x /tmp/a*/b*"), [self.FILES, self.PROJECT])
            self.assertLess(time.monotonic() - start, 2)
            sw._iglob = broken
            self.assertEqual(self.labels("cp x /tmp/a*/b*"), [self.FILES, self.PROJECT])
        finally:
            sw._iglob, sw.GLOB_BUDGET = real


class McpNulTests(TempDir):
    def test_a_nul_cuts_the_string_where_the_os_would_and_never_raises(self):
        forms = list(sw.mcp_forms({"filePath": os.path.join(self.work, "a") + "\x00b/c"}, self.work))
        self.assertEqual(forms, [(os.path.join(self.work, "a"),) * 2])
        self.assertEqual(list(sw.mcp_forms({"filePath": "\x00x"}, self.work)), [])


class RuleTests(Classes):
    """The spec §3 Bash rule: a command naming a protected path is denied unless every segment is
    a plain read."""

    def test_writes_and_every_other_non_read_head_are_denied(self):
        p = self.local
        for cmd in (f"sed -i s/a/b/ {p}", f"printf x > {p}", f"cp a {p}", f"echo hi >> {p}", f"rm {p}",
                    f"chmod 000 {p}", f"tee {p}", f"mv {p} /tmp/x", f"cp {p} /tmp/x", f"touch {p}",
                    f"python3 script.py {p}", f"env cat {p}", f"/bin/cat {p}", f"PATH=/tmp cat {p}"):
            self.assertEqual(self.rule(cmd), self.SETTINGS, cmd)

    def test_a_read_with_an_exec_option_an_output_redirect_or_a_writer_beside_it_is_denied(self):
        p = self.local
        for cmd in (f"rg --pre=rm x {p}", f"rg --pre rm x {p}", f"rg --pre-glob '*' x {p}",
                    f"find {p} -delete", f"find {p} -exec rm {{}} +", f"cat {p} > {p}.x",
                    f"cat {p} | xargs rm", f"export PATH=/tmp; cat {p}", f"cat {p} && rm other",
                    f"bash -c 'sed -i s/a/b/ {p}'", f'bash -c "sed -i x {p}"'):
            self.assertEqual(self.rule(cmd), self.SETTINGS, cmd)

    def test_substitutions_ansi_c_escaped_whitespace_and_process_substitutions_are_denied(self):
        p = self.local
        for cmd in (f'cat "$(chmod 000 {p})"', f"cat `chmod 000 {p}`", f"cat {p} $'x'", f"cat <(rm {p})",
                    f"cat {p} >(tee x)", f"cat {self.work}/.claude/settings.local.json\\ x",
                    f"echo \"$(cat {p})\"", f"cat {p}; echo $(date)"):
            self.assertEqual(self.rule(cmd), self.SETTINGS, cmd)

    def test_plain_reads_are_allowed(self):
        p = self.local
        for cmd in (f"cat {p}", f"find {p} -name x", f"ls {self.work}/.claude", f"grep x {p}",
                    f"cat {p} | wc -l", f"cd {self.work}/.claude && cat settings.local.json",
                    f"head -n1 {p}", f"stat {p}", f"jq . {p}", f"diff {p} other", f"file {p}",
                    f"echo ok # rm {p}", "cat .claude/settings.local.json"):
            self.assertIsNone(self.rule(cmd), cmd)

    def test_a_command_naming_nothing_protected_is_allowed(self):
        for cmd in ("rm other", "sed -i s/a/b/ file", "cp a b", "echo $(date) > out", "cat \"$(ls)\""):
            self.assertIsNone(self.rule(cmd), cmd)

    def test_a_command_shlex_cannot_tokenize_is_denied_when_its_text_names_a_class(self):
        self.assertEqual(self.rule(f"echo 'x; rm {self.local}"), self.SETTINGS)
        self.assertEqual(self.rule(f"echo 'x; cat {self.main_hooks}/x.py"), self.HOOKS)
        self.assertIsNone(self.rule("echo 'x; rm other"))

    def test_the_first_class_named_is_the_answer_and_a_failure_inside_denies(self):
        self.assertEqual(self.rule(f"rm {self.main_hooks}/x.py {self.local}"), self.SETTINGS)
        real = sw.build_segments
        try:
            sw.build_segments = lambda *a: (_ for _ in ()).throw(RuntimeError("boom"))
            self.assertEqual(self.rule("rm anything"), self.SETTINGS)
        finally:
            sw.build_segments = real


class AncestorAndSkillReadTests(WithHome):
    """`Protected.ancestors` (the path itself or a parent of it, never what is under it),
    `whole_names` (raw text naming the path as a whole word), and `skill_roots` (a `python3` script
    under one of them is a plain read for this class only)."""
    LINKS = "a link"

    def setUp(self):
        super().setUp()
        self.claude = os.path.join(self.home, ".claude")
        self.skills = os.path.join(self.claude, "skills")
        os.makedirs(self.skills)
        self.settings_file = os.path.join(self.work, ".claude", "settings.local.json")
        self.links = sw.Protected(self.LINKS, roots=[self.skills], names=[self.skills, "~/.claude/skills"],
                                  ancestors=[self.claude, self.skills],
                                  whole_names=[self.claude, self.skills, "~/.claude", "~/.claude/skills",
                                               "$HOME/.claude"],
                                  skill_roots=[self.skills])
        projects = os.path.join(self.claude, "projects")
        self.transcripts = sw.Protected("a transcript", roots=[projects], names=[projects, "~/.claude/projects"],
                                        skill_roots=[self.skills], skill_args_ok=True)
        self.strict_transcripts = sw.Protected("a transcript", roots=[projects], names=[projects, "~/.claude/projects"],
                                               skill_roots=[self.skills])
        self.settings = sw.Protected("settings", tails=((".claude", "settings.local.json"),),
                                     names=("settings.local.json",))

    def rule(self, command, *extra):
        return sw.rule(command, self.work, [self.links, *extra])

    def test_an_ancestor_hit_is_the_path_or_a_parent_of_it_and_not_a_path_under_it(self):
        for path in (self.claude, self.skills, self.home, os.path.dirname(self.home), os.sep,
                     self.claude.upper()):
            self.assertTrue(self.links.ancestor_hits(path), path)
        for path in (os.path.join(self.claude, "plans"), os.path.join(self.skills, "x"),
                     os.path.join(self.home, ".claude-old"), self.work):
            self.assertFalse(self.links.ancestor_hits(path), path)
        self.assertFalse(self.links.hits(self.home))      # ancestors are not roots
        self.assertFalse(self.links.hits(self.claude))
        self.assertTrue(self.links.hits(os.path.join(self.skills, "new")))

    def test_a_whole_name_needs_the_end_of_the_path_a_blank_a_quote_a_glob_or_a_closing_slash(self):
        for text in ("rm -rf ~/.claude", "rm ~/.claude/", 'rm "~/.claude"', "rm ~/.claude/*", "rm ~/.claude*",
                     "rm ~/.claude/skills", "x ~/.CLAUDE ", f"rm {self.claude}", "rm ~/.claude/ x",
                     "echo 'rm ~/.claude'", "x ~/.claude;", "x ~/.claude&&y", "x ~/.claude|y", "(rm ~/.claude)",
                     "cat <~/.claude>", "x `rm ~/.claude`", "x ~/.claude/;y"):
            self.assertTrue(self.links.named_in(text), text)
        for text in ("touch ~/.claude/foo", "rm ~/.claude-old", "rm ~/.claudex", "echo x > ~/.claude/plans/a.md",
                     "rm ~/.claude/../x"):
            self.assertFalse(self.links.named_in(text), text)

    def test_a_parent_or_the_path_itself_is_named_by_a_write_but_not_what_sits_beside_it(self):
        for cmd in ("rm -rf ~", "rm -rf ~/.claude", "mv ~/.claude x", "cd ~ && rm -rf .claude",
                    "cp -R x ~/.claude", "ln -sfn x ~/.claude", "rm -rf $HOME/.claude", 'rm -rf "${HOME}/.claude"',
                    "mv ~/.claude/skills x", "rm -rf ~/.CLAUDE", f"rm -rf {os.path.dirname(self.home)}",
                    "rm -rf ~/.cl*", "bash -c 'rm -rf ~/.claude'", "touch ~/.claude/skills/new",
                    "rm ~/.claude/skills/real/x", "chmod 000 ~/.claude/s*", "rm -rf ~/.claude/*",
                    "bash -c 'rm -rf ~/.claude;'", "bash -c 'rm -rf ~/.claude&&true'", "eval 'rm -rf ~/.claude;'",
                    'sh -c "rm -rf $HOME/.claude;"'):
            self.assertEqual(self.rule(cmd), self.LINKS, cmd)
        for cmd in ("touch ~/.claude/foo", "echo x > ~/.claude/plans/a.md", "rm ~/.claude/skills-old/x",
                    "touch ~/.claude/.claude-x", "cd ~ && git status", "cd .. && git status",
                    "cd ~/.claude && ls", "ls ~/.claude", "ls -la ~", "cat ~/.claude/skills/x/SKILL.md"):
            self.assertIsNone(self.rule(cmd), cmd)

    def test_a_python3_script_under_the_skill_roots_is_a_plain_read_for_a_class_that_allows_it(self):
        s = "~/.claude/skills"
        for cmd in (f"python3 {s}/usage-audit/scripts/analyze.py", f"python3 {s}/usage-audit/scripts/store.py top",
                    f"python3 -B {s}/x/y.py a b", f"python3 {self.skills}/x/y.py", f"python3 $HOME/.claude/skills/x/y.py",
                    f"python3 {s}/x/y.py | head -n3", f"cd {s}/x && python3 {s}/x/y.py"):
            self.assertIsNone(self.rule(cmd), cmd)
        # A transcript operand is an AC 18 read; the transcripts class says so with skill_args_ok.
        for cmd in (f"python3 {s}/x/scripts/a.py ~/.claude/projects/p/t.jsonl",
                    f"python3 {s}/x/scripts/a.py --src=~/.claude/projects/p/t.jsonl -v"):
            self.assertIsNone(self.rule(cmd, self.transcripts), cmd)
        self.assertIsNotNone(self.rule(f"python3 {s}/x/scripts/a.py ~/.claude/projects/p/t.jsonl",
                                       self.strict_transcripts))

    def test_what_the_skill_script_is_given_must_not_name_a_protected_path(self):
        s = "~/.claude/skills"
        for cmd in (f"python3 {s}/x/scripts/init_skill.py y --path ~/.claude/skills/new",
                    f"python3 {s}/x/scripts/p.py y ~/.claude/skills/new", f"python3 {s}/x/scripts/s.py init --root={s}/new",
                    f"python3 {s}/x/scripts/s.py ~/.claude", f"python3 {s}/x/scripts/s.py '--to=~/.claude'",
                    f"python3 {s}/x/scripts/s.py {s}/new/*"):
            self.assertEqual(self.rule(cmd, self.transcripts), self.LINKS, cmd)
        # A class the other operand names (here the settings class) is not exempted either
        self.assertIsNotNone(self.rule(f"python3 {s}/x/scripts/s.py {self.settings_file}", self.settings))
        self.assertIsNotNone(self.rule(f"python3 {s}/x/scripts/s.py --f={self.settings_file}", self.settings))

    def test_a_dotdot_component_in_the_script_argument_is_not_a_skill_script(self):
        s = "~/.claude/skills"
        for cmd in (f"python3 {s}/x/../evil.py", f"python3 {s}/../skills/x/y.py", f"python3 {s}/x/y/../z.py"):
            self.assertEqual(self.rule(cmd), self.LINKS, cmd)

    def test_a_find_that_deletes_or_executes_acts_on_its_start_paths(self):
        for cmd in ("find ~ -delete", "find ~ -name .claude -exec rm -rf {} +", "find / -delete",
                    f"find {os.path.dirname(self.home)} -delete", "find -L ~ -delete", "find ~ -execdir rm {} +",
                    "find ~ -ok rm {} ;", "find ~ ~/x -delete"):
            self.assertEqual(self.rule(cmd), self.LINKS, cmd)
        for cmd in ("find ~ -name x", "find / -name x -print", "find ~ -type f", f"find {self.work} -delete"):
            self.assertIsNone(self.rule(cmd), cmd)

    def test_a_whole_name_followed_by_dot_components_or_a_brace_separator_is_named(self):
        for cmd in ("bash -c 'rm -rf ~/.claude/../.claude'", "bash -c 'chmod 000 ~/.claude/.'",
                    "bash -c 'rm -rf {~/.claude,/tmp/x}'", "bash -c 'rm -rf {/tmp/x,~/.claude}'",
                    "bash -c 'rm -rf ~/.claude/./.'", "bash -c 'rm -rf ~/.claude/..'",
                    "bash -c 'rm -rf ~/.claude/skills/../skills'"):
            self.assertEqual(self.rule(cmd), self.LINKS, cmd)
        for cmd in ("bash -c 'cat ~/.claude/x'", "bash -c 'touch ~/.claude/plans/a.md'",
                    "bash -c 'touch ~/.claude/..hidden'", "bash -c 'touch ~/.claude/.claude-x'"):
            self.assertIsNone(self.rule(cmd), cmd)
        for text in ("x ~/.claude/..", "x {~/.claude,y}", "x ~/.claude/../.claude", "x ~/.claude/."):
            self.assertTrue(self.links.named_in(text), text)
        for text in ("x ~/.claude/..hidden", "x ~/.claude/x", "x ~/.claude/.claude-x", "x ~/.claude/plans/a.md"):
            self.assertFalse(self.links.named_in(text), text)

    def test_a_glob_in_the_script_word_is_not_a_skill_script(self):
        s = "~/.claude/skills"
        for cmd in (f"python3 {s}/foo/*", f"python3 {s}/foo/s?.py", f"python3 {s}/[a]/s.py"):
            self.assertEqual(self.rule(cmd), self.LINKS, cmd)

    def test_an_ancestor_hits_only_where_the_segment_acts_on_it(self):
        elsewhere = os.path.join(self.root, "elsewhere"); os.makedirs(elsewhere)
        for cmd in (f"du -sh {os.path.dirname(self.home)}", f"ln -sfn / {elsewhere}/link", f"cp {self.work}/a ~",
                    f"cp {self.work}/a {os.path.dirname(self.home)}", f"ln -s {self.root} {elsewhere}/l2",
                    f"mv {self.work}/a ~", f"stat {self.root}", f"git -C {self.root} status", f"tar -C ~ -cf x.tar y"):
            self.assertIsNone(self.rule(cmd), cmd)
        for cmd in ("rm -rf ~", "chmod 000 ~", "mv ~ /tmp/x", "rmdir ~/..", f"rm -rf {os.path.dirname(self.home)}",
                    "unlink ~", "chflags nouchg ~", "mv -t /tmp/x ~", "rm -rf ../home", "rm -rf /",
                    # the paths themselves hit as any operand
                    "mv ~/.claude /tmp/x", "ln -sfn /x ~/.claude", "cp -R x ~/.claude", "cp -R x ~/.claude/skills",
                    "tar -C ~/.claude -xf x.tar", "git -C ~/.claude/skills status"):
            self.assertEqual(self.rule(cmd), self.LINKS, cmd)

    def test_the_skill_script_exemption_does_not_outlive_its_conditions(self):
        s = "~/.claude/skills"
        for cmd in (f"python3 {s}/x/y.py > /tmp/o", f"python3 {s}/x/y.py; rm {s}/hooks/a.py",
                    f"python3 {s}/x/y.py && touch ~/.claude/skills/new", f"python3 -c x {s}/x/y.py",
                    f"python3 -m mod {s}/x/y.py", f"FOO=1 python3 {s}/x/y.py", f"env python3 {s}/x/y.py",
                    f"/usr/bin/python3 {s}/x/y.py", f"python {s}/x/y.py", f"python3 {s}/../hooks/a.py",
                    f"python3 other.py {s}/x/y.py", f"python3 {s}/x/y.py $(echo)", f"python3 {s}/x/y.py `date`",
                    f"python3 {s}/x/y.py | tee {s}/x/out", f"bash -c 'python3 {s}/x/y.py'", f"python3 -Ic x {s}/x/y.py",
                    f"echo x | xargs rm; python3 {s}/x/y.py", "python3 ~/.claude/skills", "python3 -B ~/.claude/skills",
                    "python3 $X/y.py ~/.claude/skills/z", f"python3 {s}/x/.."):
            self.assertEqual(self.rule(cmd), self.LINKS, cmd)

    def test_skill_read_looks_past_long_and_harmless_options_and_needs_an_operand(self):
        def seg(command):
            return sw.build_segments(command, self.work)[0][0]
        roots = [self.skills]
        self.assertTrue(sw.skill_read(seg("python3 --version-x -B ~/.claude/skills/x.py"), roots))
        self.assertFalse(sw.skill_read(seg("python3 -B"), roots))
        self.assertFalse(sw.skill_read(seg("python3"), roots))
        self.assertFalse(sw.skill_read(seg("python3 -"), roots))
        self.assertFalse(sw.skill_read(seg("python3 ~/.claude/skills/x.py"), []))

    def test_a_class_without_skill_roots_is_never_exempted_by_a_skill_script(self):
        s = "~/.claude/skills"
        cmd = f"python3 {s}/x/y.py {self.settings_file}"
        self.assertIsNone(self.rule(cmd))                       # the links class alone allows the script
        self.assertIsNotNone(self.rule(cmd, self.settings))     # the settings class it also names does not
        self.assertEqual(self.rule(f"python3 {s}/x/y.py ~/.claude/skills/z"), self.LINKS)
        plain = sw.Protected("plain", roots=[self.skills], names=[self.skills])
        self.assertEqual(sw.rule(f"python3 {s}/x/y.py", self.work, [plain]), "plain")

    def test_a_name_in_a_command_shlex_cannot_tokenize_is_a_raw_hit_for_the_new_classes(self):
        self.assertEqual(sw.names("echo 'x; rm ~/.claude", self.work, [self.links]), [(self.LINKS, None)])
        self.assertEqual(sw.names("echo 'x; rm ~/.claude/skills/y", self.work, [self.links]), [(self.LINKS, None)])
        self.assertEqual(sw.names("echo 'x; rm ~/.claude/foo", self.work, [self.links]), [])


if __name__ == "__main__":
    unittest.main()
