#!/usr/bin/env python3
"""Tests for gate-state-guard.py and its registration.

Run: python3 claude/hooks/test_gate_state_guard.py

The guard is a speed bump against agent drift, not a boundary (see its docstring). Every case
that touches the extra scanner uses a FIXTURE pointer and scanner under a temp HOME; nothing here
reads or prints the real pointer or scanner path.
"""
import importlib.util, io, json, os, pwd, re, shutil, subprocess, sys, tempfile, time, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
HOOK = os.path.join(HERE, "gate-state-guard.py")
results = []
STDERRS = []        # every deny message seen, for the "never leaks" checks


def check(name, cond, detail=""):
    results.append((name, cond))
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  -- " + detail) if detail and not cond else ""))


def payload(tool, **ti):
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": ti}


def mcp_payload(tool_input, cwd=None, tool="mcp__chrome-devtools__take_screenshot"):
    data = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input}
    if cwd:
        data["cwd"] = cwd
    return data


def run(data, home, state=None, extra_env=None):
    """Run the hook as a subprocess under HOME=home. Returns (exit_code, stderr)."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDE_AUDIT_STATE_DIR", "CLAUDE_PROJECT_DIR")}
    env["HOME"] = home
    if state is not None:
        env["CLAUDE_AUDIT_STATE_DIR"] = state
    env.update(extra_env or {})
    raw = data if isinstance(data, str) else json.dumps(data)
    p = subprocess.run([sys.executable, HOOK], input=raw, env=env, capture_output=True, text=True,
                       timeout=30)
    if p.returncode == 2:
        STDERRS.append(p.stderr)
    return p.returncode, p.stderr


def make_home(td, name, pointer="valid"):
    """A fixture HOME: default state dir, a scanner with a sibling file, and a pointer."""
    home = os.path.join(td, name)
    os.makedirs(os.path.join(home, ".claude", ".audit-state"))
    os.makedirs(os.path.join(home, ".config", "ai-workflow"))
    os.makedirs(os.path.join(home, "scanners"))
    scanner = os.path.join(home, "scanners", "scan.py")
    open(scanner, "w").close()
    open(os.path.join(home, "scanners", "dossier.md"), "w").close()
    ptr = os.path.join(home, ".config", "ai-workflow", "extra-scanner")
    if pointer == "valid":
        open(ptr, "w").write(scanner + "\n")
    elif pointer == "symlink":
        real = os.path.join(home, "ptr-real"); open(real, "w").write(scanner + "\n")
        os.symlink(real, ptr)
    elif pointer == "fifo":
        os.mkfifo(ptr)
    elif pointer == "oversized":
        open(ptr, "w").write("/" + "a" * 5000 + "\n")
    elif pointer == "multiline":
        open(ptr, "w").write(scanner + "\n" + scanner + "\n")
    elif pointer == "relative":
        open(ptr, "w").write("scanners/scan.py\n")
    elif pointer == "nul":
        open(ptr, "w").write(scanner + "\x00x\n")
    return home, scanner, ptr


def edit_cases(td):
    home, scanner, ptr = make_home(td, "h1")
    custom = os.path.join(td, "custom-state"); os.makedirs(custom)
    default = os.path.join(home, ".claude", ".audit-state")
    targets = {"env state dir": os.path.join(custom, "s1.skip"),
               "default state dir (env var set)": os.path.join(default, "s1.skip.audit-guard"),
               "pointer": ptr, "extra scanner": scanner,
               "scanner's directory (it reads files beside itself)":
                   os.path.join(home, "scanners", "dossier.md")}
    for label, path in targets.items():
        for tool, key in (("Write", "file_path"), ("Edit", "file_path"),
                          ("NotebookEdit", "notebook_path")):
            c, e = run(payload(tool, **{key: path}), home, custom)
            check(f"8. {tool} to the {label} is denied", c == 2 and "gate-state-guard" in e,
                  f"code={c} err={e[:100]}")

    for label, d in (("env state dir", custom), ("default state dir", default)):
        c, _ = run(payload("Write", file_path=d), home, custom)
        check(f"8. a Write naming the {label} itself is denied", c == 2, f"code={c}")

    c, _ = run(payload("Write", file_path=os.path.join(default, "new", "deep", "f")), home, custom)
    check("8. a not-yet-existing file inside the state dir is denied", c == 2, f"code={c}")

    alias = os.path.join(td, "alias"); os.symlink(custom, alias)
    c, _ = run(payload("Write", file_path=os.path.join(alias, "x.skip")), home, custom)
    check("8. a path through a symlinked ancestor is denied", c == 2, f"code={c}")

    c, _ = run(payload("Write", file_path=os.path.join(home, ".claude", "zz", "..", ".audit-state", "x")),
               home, custom)
    check("8. a path with .. resolving into the state dir is denied", c == 2, f"code={c}")

    c, _ = run(payload("Write", file_path=os.path.join(home, ".CLAUDE", ".AUDIT-STATE", "x")), home, custom)
    check("8. a different-case path into the state dir is denied", c == 2, f"code={c}")

    # Case variants of targets that do not exist yet (pointer absent; env state dir absent).
    bare = os.path.join(td, "bare"); os.makedirs(bare)
    gone = os.path.join(td, "nostate")
    c, _ = run(payload("Write", file_path=os.path.join(bare, ".CONFIG", "AI-Workflow", "extra-scanner")),
               bare, gone)
    check("8. a case variant of an absent pointer is denied", c == 2, f"code={c}")
    c, _ = run(payload("Write", file_path=os.path.join(td, "NOSTATE", "x")), bare, gone)
    check("8. a case variant of an absent CLAUDE_AUDIT_STATE_DIR is denied", c == 2, f"code={c}")

    # 10. allowed
    c, e = run(payload("Write", file_path=os.path.join(home, ".claude", ".audit-state-old", "x")),
               home, custom)
    check("10. Edit-family on a sibling .audit-state-old path is allowed", c == 0 and not e, f"code={c}")
    for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("NotebookEdit", "notebook_path")):
        c, e = run(payload(tool, **{key: os.path.join(td, "unrelated", "f.py")}), home, custom)
        check(f"10. {tool} on an unrelated path is allowed", c == 0 and not e, f"code={c} err={e[:80]}")
    c, _ = run(payload("Bash", command="git status && ls /usr/bin"), home, custom)
    check("10. an unrelated Bash command is allowed", c == 0, f"code={c}")
    for label, path in targets.items():
        c, _ = run(payload("Read", file_path=path), home, custom)
        check(f"10. the Read tool on the {label} is allowed", c == 0, f"code={c}")
    c, _ = run(payload("Grep", pattern="x", path=default), home, custom)
    check("10. the Grep tool on the state dir is allowed", c == 0, f"code={c}")


def bash_cases(td):
    home, scanner, ptr = make_home(td, "h2")
    custom = os.path.join(td, "custom-state2"); os.makedirs(custom)
    default = os.path.join(home, ".claude", ".audit-state")
    cmds = [
        f"touch {custom}/x.skip",
        f"echo hi > {default}/s1.skip",
        f"cp /tmp/a {default}/s1.skip",
        f"touch ~/.claude/.audit-state/x",
        f"touch $HOME/.claude/.audit-state/x",
        "touch ${HOME}/.claude/.audit-state/x",
        "TOUCH ~/.CLAUDE/.AUDIT-STATE/x",
        "touch /tmp/.audit-state-old/x",
        f"cat {default}/s1.skip",
        f"cat {ptr}",
        "cat ~/.config/ai-workflow/extra-scanner",
        "cp /tmp/a $HOME/.config/ai-workflow/extra-scanner",
        "echo x > ${HOME}/.config/ai-workflow/extra-scanner",
        "TOUCH ~/.CONFIG/ai-workflow/EXTRA-SCANNER",
        f"touch {scanner}",
        "touch ~/scanners/scan.py",
        "echo x > $HOME/scanners/dossier.md",
        'touch "$CLAUDE_AUDIT_STATE_DIR/x"',
        'touch "${claude_audit_state_dir}/x"',
        # 5s: quoting and path-noise forms
        'touch "$HOME"/scanners/scan.py',
        'touch "${HOME}"/.config/ai-workflow/extra-scanner',
        "touch '~'/.claude/.audit-state/x",
        "touch ~/.claude/.audit-\"state\"/x",
        "touch ~//scanners//scan.py",
        "touch ~/./.config/./ai-workflow/extra-scanner",
        "touch ~/.claude/.audit-\\state/x",
        "touch ~/.config/ai-workflow/extra-scann\\er",
    ]
    for cmd in cmds:
        c, e = run(payload("Bash", command=cmd), home, custom)
        check(f"9. Bash denied: {cmd.replace(td, '<td>')[:70]}", c == 2 and "gate-state-guard" in e,
              f"code={c} err={e[:80]}")
    # A target whose own path holds a quote still matches the normalized command.
    quoted = os.path.join(td, "o'neil-state"); os.makedirs(quoted)
    cmd = f'touch "{quoted}/x"'
    c, e = run(payload("Bash", command=cmd), home, quoted)
    check("9. Bash denied: a state dir whose path holds a quote", c == 2 and "gate-state-guard" in e,
          f"code={c} err={e[:80]}")


def mcp_cases(td):
    """AC 2, 4: an MCP call whose input holds a path into a target is denied."""
    home, scanner, ptr = make_home(td, "h6")
    custom = os.path.join(td, "mcp state"); os.makedirs(custom)    # a space: file:// decoding
    default = os.path.join(home, ".claude", ".audit-state")
    work = os.path.join(td, "mcp-work"); os.makedirs(work)
    alias = os.path.join(td, "mcp-alias"); os.symlink(custom, alias)
    inside = os.path.join(custom, "shot.png")
    elsewhere = os.path.join(work, "shot.png")
    file_url = "file://" + urllib.parse.quote(inside)

    denied = {
        "filePath": ({"filePath": inside}, work),
        "path": ({"path": inside}, work),
        "an element of filePaths": ({"filePaths": [elsewhere, inside]}, work),
        "an element of paths": ({"paths": [elsewhere, inside]}, work),
        "outputPath": ({"outputPath": inside, "format": "png"}, work),
        "savePath": ({"savePath": inside}, work),
        "a nested value under a file key": ({"opts": {"deep": [{"dest_file": inside}]}}, work),
        "a nested value under a path key": ({"outputPath": {"dir": {"x": inside}}}, work),
        "a slash string under a key that is neither": ({"selector": inside}, work),
        "a bare filename, cwd in the state dir": ({"filePath": "shot.png"}, custom),
        "a bare filename under a nested key": ({"a": {"b": {"filePath": "shot.png"}}}, custom),
        "a file:// URL, percent-encoded": ({"url": file_url}, work),
        "a file:// URL under a path key": ({"filePath": file_url}, work),
        "a file:// URL with a host": ({"url": "file://localhost" + urllib.parse.quote(inside)}, work),
        "a ~/ form into the default state dir": ({"filePath": "~/.claude/.audit-state/x.skip"}, work),
        "a relative form": ({"filePath": os.path.relpath(inside, work)}, work),
        "a .. form": ({"filePath": os.path.join(work, "..", "mcp state", "x")}, work),
        "a different-case form": ({"filePath": os.path.join(td, "MCP STATE", "x")}, work),
        "a symlinked ancestor": ({"filePath": os.path.join(alias, "x")}, work),
        "the pointer": ({"filePath": ptr}, work),
        "the extra scanner": ({"filePath": scanner}, work),
        "a path with an unrelated :// inside it": ({"filePath": inside + "/x://y"}, work),
        "a list as tool input": ([inside], work),
        "a FILE:// URL under a non-path key": ({"url": "FILE://" + urllib.parse.quote(inside)}, work),
        "a File:// URL under a non-path key": ({"url": "File://" + urllib.parse.quote(inside)}, work),
        "a single-slash file:/ URL under a non-path key": ({"url": "file:" + urllib.parse.quote(inside)}, work),
        "a scheme segment cancelled by .. under a path key": (
            {"path": "a://" + "../" * 30 + inside.lstrip("/")}, work),
        "a mid-string :// cancelled by .. under another key": (
            {"destination": custom + "/x://../file"}, work),
        "a file: URL with no slash after the colon": ({"url": "file:" + inside.lstrip("/")}, work),
        "a file URL with a leading space": ({"url": " file://" + urllib.parse.quote(inside)}, work),
        "a file URL with a tab inside the scheme": ({"url": "fi\tle://" + urllib.parse.quote(inside)}, work),
        "a file URL with a newline after the scheme": ({"url": "file:\n//" + urllib.parse.quote(inside)}, work),
        "a file: URL with backslashes": ({"url": "file:" + inside.replace("/", "\\")}, work),
        "a mixed-case FilePath key": ({"FilePath": inside}, work),
        "a mixed-case OUTPUTFILE key": ({"OUTPUTFILE": inside}, work),
        "a mixed-case savePATH key": ({"savePATH": inside}, work),
        "a keyed bare filename, cwd in the state dir, next to a URL": (
            {"filePath": "shot.png", "url": "https://x/y"}, custom),
        "a long .. chain whose normalized path is short": (
            {"filePath": "x/" + "../" * 500 + inside}, work),
    }
    for label, (ti, cwd) in denied.items():
        c, e = run(mcp_payload(ti, cwd), home, custom)
        check(f"2. MCP denied: {label}", c == 2 and "gate-state-guard" in e, f"code={c} err={e[:100]}")

    c, e = run(mcp_payload({"filePath": "x.skip"}, work), home, custom,
               extra_env={"CLAUDE_PROJECT_DIR": custom})
    check("2. MCP denied: a bare filename, the project dir is the state dir", c == 2, f"code={c}")
    c, e = run(mcp_payload({"filePath": "x.skip"}), home, custom,
               extra_env={"CLAUDE_PROJECT_DIR": default})
    check("2. MCP denied: a bare filename, no cwd, the project dir is the default state dir",
          c == 2, f"code={c}")
    c, e = run(mcp_payload({"filePath": "x.skip"}, work), home, custom,
               extra_env={"CLAUDE_PROJECT_DIR": work})
    check("4. MCP allowed: a bare filename, cwd and project dir elsewhere", c == 0 and not e,
          f"code={c} err={e[:100]}")

    # A symlink named like a URL scheme (`a:`, planted by Bash) turns `a://...` into a path.
    scheme_work = os.path.join(td, "mcp-scheme-work"); os.makedirs(scheme_work)
    os.symlink(custom, os.path.join(scheme_work, "a:"))
    c, e = run(mcp_payload({"filePath": "a://x.skip"}, scheme_work), home, custom)
    check("2. MCP denied: a symlink named like a URL scheme under the cwd", c == 2 and "gate-state-guard" in e,
          f"code={c} err={e[:100]}")
    c, e = run(mcp_payload({"filePath": "a://x.skip"}, work), home, custom,
               extra_env={"CLAUDE_PROJECT_DIR": scheme_work})
    check("2. MCP denied: a symlink named like a URL scheme under the project dir", c == 2, f"code={c}")
    c, e = run(mcp_payload({"filePath": "a://x.skip"}, work), home, custom)
    check("4. MCP allowed: `a://` with no such entry is a URL", c == 0 and not e, f"code={c} err={e[:100]}")

    c, e = run(mcp_payload({"filePath": inside}, work, tool="mcp__any__tool"), home, custom)
    check("2. MCP denied: another server and tool", c == 2, f"code={c}")
    c, e = run(mcp_payload({"filePath": inside}, work), home, custom)
    check("2. the message names the target class, not the path",
          c == 2 and "the gate state dir" in e and "mcp state" not in e and "shot.png" not in e, e[:200])
    c, e = run(mcp_payload({"filePath": ptr}, work), home, custom)
    check("2. the pointer class is named for an MCP path", "the scanner pointer" in e, e[:200])

    allowed = {
        "a path elsewhere": ({"filePath": elsewhere}, work),
        "several paths elsewhere": ({"paths": [elsewhere, os.path.join(work, "b.png")], "path": work}, work),
        "a sibling .audit-state-old": ({"filePath": os.path.join(home, ".claude", ".audit-state-old", "x")},
                                       work),
        "no paths": ({"selector": "#a", "count": 3, "full": True, "uid": "1_2", "x": None}, work),
        "an https URL": ({"url": "https://a/b/.audit-state/x"}, work),
        "an https URL under a path key": ({"filePath": "https://a/b"}, work),
        "a keyed https URL, cwd in the state dir": ({"filePath": "https://a/b"}, custom),
        "an https URL under another key, cwd in the state dir": ({"url": "https://x/y"}, custom),
        "a huge padded string": ({"filePath": "/a" * 100000}, work),
        "an empty path": ({"filePath": ""}, work),
        "a file:// URL with a host and no path": ({"url": "file://nohost"}, work),
        "a non-string under a path key": ({"filePath": 7, "paths": [1, None]}, work),
        "a bare filename, cwd elsewhere": ({"filePath": "shot.png"}, work),
        "no tool input": ({}, work),
        "a list as tool input": ([elsewhere], work),
        "no tool input at all": (None, work),
    }
    for label, (ti, cwd) in allowed.items():
        c, e = run(mcp_payload(ti, cwd), home, custom)
        check(f"4. MCP allowed: {label}", c == 0 and not e, f"code={c} err={e[:100]}")
    start = time.monotonic()
    run(mcp_payload({"filePath": "/a" * 100000, "paths": ["/b" * 100000]}, work), home, custom)
    check("4. a 200 KB padded string is judged well under a second", time.monotonic() - start < 1,
          f"{time.monotonic() - start:.2f}s")


def settings_local_cases(td):
    """AC 6, 5: `.claude/settings.local.json` is the human's: Edit-family (requested and resolved
    path, any case, a leaf symlink), Bash per §3, and MCP paths."""
    home, scanner, ptr = make_home(td, "h8")
    proj = os.path.join(td, "proj"); os.makedirs(os.path.join(proj, ".claude"))
    it = os.path.join(proj, ".claude", "settings.local.json")
    open(it, "w").write("{}")
    alias = os.path.join(td, "claude-alias"); os.symlink(os.path.join(proj, ".claude"), alias)
    proj2 = os.path.join(td, "proj2"); os.makedirs(os.path.join(proj2, ".claude"))
    leaf_target = os.path.join(td, "leaf-target.json"); open(leaf_target, "w").write("{}")
    leaf = os.path.join(proj2, ".claude", "settings.local.json"); os.symlink(leaf_target, leaf)
    named = {"the file": it, "a not-yet-existing one": os.path.join(td, "new", ".claude", "settings.local.json"),
             "a different case": os.path.join(proj, ".CLAUDE", "Settings.Local.JSON"),
             "a symlinked ancestor": os.path.join(alias, "settings.local.json"),
             "a leaf symlink": leaf, "a .. form": os.path.join(proj, "x", "..", ".claude", "settings.local.json")}
    for label, path in named.items():
        for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("NotebookEdit", "notebook_path")):
            c, e = run(payload(tool, **{key: path}), home)
            check(f"6. {tool} to the settings.local.json, {label}, is denied",
                  c == 2 and "a settings file" in e and path not in e, f"code={c} err={e[:100]}")
    data = payload("Write", file_path=".claude/settings.local.json"); data["cwd"] = proj
    c, e = run(data, home)
    check("6. a relative path is resolved against the payload cwd", c == 2 and "a settings file" in e, f"code={c}")

    for cmd in (f"sed -i s/a/b/ {it}", f"printf x > {it}", f"cp a {it}", f"echo x >> {it}", f"rm {it}",
                f"chmod 000 {it}", f"cd {proj}/.claude && sed -i x settings.local.json",
                f"tee {os.path.join(alias, 'settings.local.json')}", 'cat "$(chmod 000 ' + it + ')"',
                'rm "$PWD/.claude/settings.local.json"', f"bash -c 'rm {it}'"):
        c, e = run(payload("Bash", command=cmd), home)
        check(f"6. Bash denied: {cmd.replace(td, '<td>')[:70]}", c == 2 and "a settings file" in e,
              f"code={c} err={e[:100]}")
    for cmd in (f"cat {it}", f"grep x {it} | wc -l", f"ls {proj}/.claude", f"cd {proj}/.claude && cat settings.local.json"):
        c, e = run(payload("Bash", command=cmd), home)
        check(f"6. Bash allowed: {cmd.replace(td, '<td>')[:70]}", c == 0 and not e, f"code={c} err={e[:100]}")
    c, e = run(payload("Read", file_path=it), home)
    check("6. the Read tool on it is allowed", c == 0, f"code={c}")

    work = os.path.join(td, "mcp-settings-work"); os.makedirs(work)
    for label, ti in (("filePath", {"filePath": it}), ("a relative path", {"path": os.path.relpath(it, work)}),
                      ("an element of paths", {"paths": ["/x", it]}), ("a symlinked ancestor",
                      {"filePath": os.path.join(alias, "settings.local.json")}),
                      ("a file:// URL", {"url": "file://" + it}), ("a leaf symlink", {"filePath": leaf}),
                      ("a different case", {"filePath": it.upper()})):
        c, e = run(mcp_payload(ti, work), home)
        check(f"5. MCP denied: settings.local.json via {label}", c == 2 and "a settings file" in e,
              f"code={c} err={e[:100]}")
    for label, path in (("a .bak sibling", it + ".bak"), ("a non-.claude parent", os.path.join(proj, "settings.local.json")),
                        ("claude/ without the dot", os.path.join(proj, "claude", "settings.local.json"))):
        c, e = run(payload("Write", file_path=path), home)
        check(f"10. Edit-family on {label} is allowed", c == 0 and not e, f"code={c} err={e[:100]}")
        c, e = run(mcp_payload({"filePath": path}, work), home)
        check(f"4. MCP allowed: {label}", c == 0 and not e, f"code={c} err={e[:100]}")


def settings_json_cases(td):
    """AC 7, 5: a project `.claude/settings.json` is judged on the file the edit would leave: denied
    when that file holds a risky key (`disableAllHooks`, `hooks`, any `env` key, any `enabledPlugins` entry)."""
    home, scanner, ptr = make_home(td, "h9")
    proj = os.path.join(td, "proj-json"); os.makedirs(os.path.join(proj, ".claude"))
    it = os.path.join(proj, ".claude", "settings.json")
    clean = '{"permissions": {"allow": ["Bash(ls)"]}}'

    def reset(text=clean):
        open(it, "w").write(text)

    def deny(label, data):
        c, e = run(data, home)
        check(f"7. denied: {label}", c == 2 and "a settings file" in e and it not in e, f"code={c} err={e[:100]}")

    def allow(label, data):
        c, e = run(data, home)
        check(f"7. allowed: {label}", c == 0 and not e, f"code={c} err={e[:100]}")

    reset()
    for label, content in (("a Write adding disableAllHooks", '{"disableAllHooks": true}'),
                           ("a Write adding hooks", '{"hooks": {"Stop": []}}'),
                           ("a Write adding an env key", '{"env": {"PATH": "/tmp"}}'),
                           ("a Write with a \\u escape in the key", '{"\\u0068ooks": {}}'),
                           ("a Write of unparseable text naming a key", '{ // c\n "hooks": {} }'),
                           ("a Write of unparseable text with an escaped key", '{ // c\n "\\u0065nv": {"A": "1"} }'),
                           ("a Write adding enabledPlugins", '{"enabledPlugins": {"x@y": true}}'),
                           ("a Write of unparseable text naming enabledPlugins", '{ // c\n "enabledPlugins": {} }'),
                           ("a Write with a BOM", '﻿{"disableAllHooks": true}'),
                           ("a Write keeping the risky key beside a clean one", '{"permissions": {}, "hooks": {}}')):
        deny(label, payload("Write", file_path=it, content=content))
    allow("a Write of a clean file", payload("Write", file_path=it, content=clean))
    allow("a Write of a permissions change", payload("Write", file_path=it, content='{"permissions": {"deny": ["Bash(rm:*)"]}}'))
    allow("a Write of an empty enabledPlugins", payload("Write", file_path=it, content='{"enabledPlugins": {}}'))
    allow("a Write of an empty env",payload("Write", file_path=it, content='{"env": {}}'))
    allow("a Write of unparseable text naming nothing risky", payload("Write", file_path=it, content='{ // a note\n "a": 1, }'))
    for label, content in (("a bare key", "{hooks: {}}"), ("a bare key with a trailing comma", "{disableAllHooks:true,}"),
                           ("a single-quoted \\x escape", "{'\\x68ooks': {}, }")):
        deny(f"a Write of unparseable text with {label}", payload("Write", file_path=it, content=content))

    deny("an Edit adding hooks", payload("Edit", file_path=it, old_string='{"permissions"',
                                         new_string='{"hooks": {}, "permissions"'))
    allow("an Edit changing a permission", payload("Edit", file_path=it, old_string='Bash(ls)', new_string='Bash(pwd)'))
    reset('{"disableAllHook": true}')
    deny("the second Edit of an assembly that renames a key to disableAllHooks",
         payload("Edit", file_path=it, old_string='Hook"', new_string='Hooks"'))
    reset('{"zooks": 1, "a": "zooks"}')
    deny("an Edit with replace_all", payload("Edit", file_path=it, old_string="zooks", new_string="hooks",
                                             replace_all=True))
    deny("an Edit without replace_all (the first match)", payload("Edit", file_path=it, old_string="zooks",
                                                                   new_string="hooks"))
    allow("an Edit that leaves the file clean", payload("Edit", file_path=it, old_string='"a": "zooks"',
                                                       new_string='"a": "x"'))
    deny("an Edit whose old_string is absent", payload("Edit", file_path=it, old_string="nowhere", new_string="x"))
    deny("a NotebookEdit onto it (the result cannot be known)", payload("NotebookEdit", notebook_path=it))
    reset(clean)

    missing = os.path.join(proj, "new", ".claude", "settings.json")
    deny("an Edit creating the file with a risky key", payload("Edit", file_path=missing, old_string="",
                                                                new_string='{"hooks": {}}'))
    allow("an Edit creating the file clean", payload("Edit", file_path=missing, old_string="", new_string="{}"))
    deny("an Edit with an old_string on a missing file", payload("Edit", file_path=missing, old_string="x", new_string="y"))
    folder = os.path.join(td, "dir-proj", ".claude", "settings.json"); os.makedirs(folder)
    deny("an Edit of a path that is a directory", payload("Edit", file_path=folder, old_string="a", new_string="b"))

    alias = os.path.join(td, "json-alias"); os.symlink(os.path.join(proj, ".claude"), alias)
    deny("a Write through a symlinked ancestor", payload("Write", file_path=os.path.join(alias, "settings.json"),
                                                         content='{"hooks": {}}'))
    deny("a Write in a different case", payload("Write", file_path=os.path.join(proj, ".CLAUDE", "Settings.JSON"),
                                                 content='{"hooks": {}}'))
    leaf_proj = os.path.join(td, "leaf-json"); os.makedirs(os.path.join(leaf_proj, ".claude"))
    target = os.path.join(td, "json-target.json"); open(target, "w").write("{}")
    os.symlink(target, os.path.join(leaf_proj, ".claude", "settings.json"))
    deny("a Write through a leaf symlink", payload("Write", file_path=os.path.join(leaf_proj, ".claude", "settings.json"),
                                                   content='{"hooks": {}}'))

    config_repo = os.path.join(td, "config-repo", "claude"); os.makedirs(config_repo)
    allow("a Write of the config repo's claude/settings.json (no dot)",
          payload("Write", file_path=os.path.join(config_repo, "settings.json"), content='{"hooks": {}}'))

    for cmd in (f"sed -i s/a/b/ {it}", f"printf '{{}}' > {it}", f"cp a {it}", f"rm {it}",
                f"cd {proj}/.claude && sed -i x settings.json", f'rm "$PWD/.claude/settings.json"',
                # a directory destination, and globs that match only on disk
                f"cp /x/settings.json {proj}/.claude/", f"cp -t {proj}/.claude /x/settings.json",
                f"mv /x/settings.json {proj}/.claude", f"ln -s /x/settings.json {proj}/.claude/",
                f"cd {proj} && cp x .c*/s*.json", f"cd {proj} && cp x .c*/settings.js?n", f"cd {proj} && rm .c*/s*",
                # a glob destination, brace groups, a write after a cd the guard cannot follow
                f"cd {proj} && cp /x/settings.json .c*/", f"cd {proj} && mv /x/settings.json .claud?",
                f"cd {proj} && cp -t .c* /x/settings.json", f"cd {proj} && tee .claude/settings.{{json,x}}",
                f"cd {proj} && tee .claude/settings.local.{{json,x}}", 'cd "$D"; cp e x.py', "cd .c*; cp e .",
                # source globs and braces, a brace destination, a two-operand cd, CDPATH
                f"cd {proj} && cp evil/s*.json .claude/", f"cd {proj} && cp evil/settings.{{json,x}} .claude/",
                f"cd {proj} && mv evil/s* .claude/", f"cd {proj} && cp settings.json .{{claude,x}}/",
                f"cd {proj} && cp -t .{{claude,x}} settings.json", "cd sub .claude && echo x > settings.json",
                "export CDPATH=~/.claude; cd hooks; echo x > x.py", "CDPATH=~/.claude; cd hooks; echo x > x.py"):
        c, e = run(payload("Bash", command=cmd), home)
        check(f"7. Bash denied: {cmd.replace(td, '<td>')[:70]}", c == 2 and "a settings file" in e, f"code={c} err={e[:100]}")
    for cmd in (f"cat {it}", f"grep x {it}", f"cat {config_repo}/settings.json", f"git -C {config_repo} status",
                'cd "$D" && git status', 'cd "$D"; ls', "cd sub; cp a b",
                'cd $X && pytest 2>&1 | tail', 'cd "$D" && cmd >/dev/null', "cd $X; cmd >&2"):
        c, e = run(payload("Bash", command=cmd), home)
        check(f"7. Bash allowed: {cmd.replace(td, '<td>')[:70]}", c == 0 and not e, f"code={c} err={e[:100]}")

    work = os.path.join(td, "mcp-json-work"); os.makedirs(work)
    for label, ti in (("filePath", {"filePath": it}), ("a relative path", {"path": os.path.relpath(it, work)}),
                      ("a symlinked ancestor", {"filePath": os.path.join(alias, "settings.json")})):
        c, e = run(mcp_payload(ti, work), home)
        check(f"5. MCP denied: .claude/settings.json via {label}", c == 2 and "a settings file" in e, f"code={c} err={e[:100]}")
    c, e = run(mcp_payload({"filePath": os.path.join(config_repo, "settings.json")}, work), home)
    check("4. MCP allowed: the config repo's claude/settings.json", c == 0 and not e, f"code={c} err={e[:100]}")


def hook_file_cases(td):
    """AC 8, 5: the files behind the `~/.claude` links (the hooks and helpers in the main checkout)
    are denied to Bash (§3) and MCP paths; Edit-family there is block-edits-on-main's job."""
    home, scanner, ptr = make_home(td, "h10")
    main = os.path.join(td, "main-checkout", "claude")
    for d in ("hooks", "agents", "commands", "skills/foo"):
        os.makedirs(os.path.join(main, d))
    for f in ("hooks/x.py", "settings.json", "CLAUDE.md", "agents/a.md", "commands/c.md", "skills/foo/SKILL.md"):
        open(os.path.join(main, f), "w").write("x")
    for name in ("hooks", "settings.json", "CLAUDE.md", "agents", "commands"):
        os.symlink(os.path.join(main, name), os.path.join(home, ".claude", name))
    os.makedirs(os.path.join(home, ".claude", "skills", "real"))
    os.symlink(os.path.join(main, "skills", "foo"), os.path.join(home, ".claude", "skills", "foo"))
    os.makedirs(os.path.join(td, "elsewhere"))
    open(os.path.join(td, "elsewhere", "f.py"), "w").write("x")

    for cmd in (f"chmod 000 {main}/hooks/x.py", f"cp y {main}/hooks/x.py", "chmod 000 ~/.claude/hooks/x.py",
                "sed -i s/a/b/ ~/.claude/hooks/x.py", "echo x >> ~/.claude/CLAUDE.md", "rm ~/.claude/agents/a.md",
                "cp y ~/.claude/commands/c.md", "echo x > ~/.claude/skills/foo/SKILL.md",
                f"sed -i x {main}/settings.json",
                "chmod 000 $HOME/.claude/hooks/x.py", "touch ${HOME}/.claude/hooks/new.py",
                "rm ~/.claude/hooks/*.py", f"rm {main}/hooks/*.py", f"rm {main}/hooks/x.p?",
                f"mv {main}/hooks/x.py /tmp/gone", f"cd {main}/hooks && sed -i x x.py",
                f"cat {main}/hooks/x.py > {main}/hooks/y.py", f'cat "$(rm {os.path.realpath(main)}/hooks/x.py)"',
                "bash -c 'rm ~/.claude/hooks/x.py'", f"bash -c 'rm {os.path.realpath(main)}/hooks/x.py'",
                f"CHMOD 000 {main.upper()}/HOOKS/X.PY",
                # a glob that matches only on disk, and a directory destination
                "chmod 000 ~/.claude/ho*", "rm ~/.claude/ho*/x.py", "cp y ~/.claude/hook?/x.py",
                "cp /tmp/CLAUDE.md ~/.claude/", "mv /tmp/CLAUDE.md ~/.claude", "cp -t ~/.claude /tmp/CLAUDE.md",
                f"cp /tmp/x.py {main}/hooks/", "ln -s /tmp/x.py ~/.claude/hooks/", f"cp /tmp/CLAUDE.md {main}/",
                # a glob destination, brace groups, a `${...}` word
                "cp /tmp/CLAUDE.md ~/.cl*/", "cp -t ~/.c* /tmp/CLAUDE.md", "tee ~/.claude/{hooks,x}/x.py",
                "cp e ${HOME:-x}/.claude/hooks/x.py"):
        c, e = run(payload("Bash", command=cmd), home)
        check(f"8. Bash denied: {cmd.replace(td, '<td>')[:70]}", c == 2 and "a guard hook file" in e and main not in e,
              f"code={c} err={e[:100]}")
    # `~/.claude/settings.json` by its link path also matches the settings-file class: either label denies
    for label, pl in (("Bash > ~/.claude/settings.json", payload("Bash", command="echo x > ~/.claude/settings.json")),
                      ("MCP filePath ~/.claude/settings.json", mcp_payload({"filePath": "~/.claude/settings.json"}, td))):
        c, e = run(pl, home)
        check(f"8. denied: {label}", c == 2 and ("a guard hook file" in e or "a settings file" in e) and main not in e,
              f"code={c} err={e[:100]}")
    for cmd in (f"cat {main}/hooks/x.py", "grep x ~/.claude/hooks/x.py", "ls ~/.claude/hooks", "cat ~/.claude/CLAUDE.md",
                f"head -n1 {main}/CLAUDE.md | wc -l", "ls ~/.claude/skills",
                "python3 ~/.claude/skills/foo/scripts/s.py", "python3 ~/.claude/skills/foo/scripts/s.py x | head -n1",
                f"rm {main}/hooks-old/x.py", f"cp {td}/elsewhere/f.py {td}/elsewhere/g.py",
                "ls -la ~/.claude/hooks 2>&1 | head -150", f"wc -l {main}/hooks/x.py 2>/dev/null | sort -rn",
                f"python3 {main}/skills/foo/scripts/s.py --help"):
        c, e = run(payload("Bash", command=cmd), home)
        check(f"8. Bash allowed: {cmd.replace(td, '<td>')[:70]}", c == 0 and not e, f"code={c} err={e[:100]}")
    for cmd in (f"python3 {main}/hooks/x.py", f"cat {main}/hooks/x.py | sort -o {main}/hooks/x.py",
                f"ls ~/.claude/hooks 2> {main}/hooks/log"):
        c, e = run(payload("Bash", command=cmd), home)
        check(f"8. Bash still denied: {cmd.replace(td, '<td>')[:70]}", c == 2 and "a guard hook file" in e,
              f"code={c} err={e[:100]}")

    work = os.path.join(td, "mcp-hook-work"); os.makedirs(work)
    for label, ti in (("a path in the main checkout", {"filePath": os.path.join(main, "hooks", "x.py")}),
                      ("a ~/.claude link", {"path": "~/.claude/hooks/x.py"}),
                      ("a new file behind a link", {"filePath": "~/.claude/hooks/new.py"}),
                      ("CLAUDE.md through its link", {"filePath": "~/.claude/CLAUDE.md"}),
                      ("settings.json behind its link", {"filePath": os.path.join(main, "settings.json")}),
                      ("a skill link", {"filePath": "~/.claude/skills/foo/SKILL.md"}),
                      ("a relative path", {"filePath": os.path.relpath(os.path.join(main, "agents", "a.md"), work)}),
                      ("a file:// URL", {"url": "file://" + os.path.join(main, "commands", "c.md")}),
                      ("a different case", {"filePath": os.path.join(main, "hooks", "X.PY")})):
        c, e = run(mcp_payload(ti, work), home)
        check(f"5. MCP denied: hook file via {label}", c == 2 and "a guard hook file" in e and main not in e,
              f"code={c} err={e[:100]}")
    for label, ti in (("a path elsewhere", {"filePath": os.path.join(td, "elsewhere", "f.py")}),
                      ("hooks-old beside the hooks", {"filePath": os.path.join(main, "hooks-old", "x.py")})):
        c, e = run(mcp_payload(ti, work), home)
        check(f"4. MCP allowed: {label}", c == 0 and not e, f"code={c} err={e[:100]}")

    for tool, key in (("Write", "file_path"), ("Edit", "file_path")):
        c, e = run(payload(tool, **{key: os.path.join(main, "hooks", "x.py")}), home)
        check(f"8. {tool} on a hook file is left to block-edits-on-main", c == 0 and not e, f"code={c} err={e[:100]}")

    # A NUL cannot reach the OS: the text before it is the path, and no error follows from it.
    for label, ti, want in (("a hook file", {"filePath": os.path.join(main, "hooks", "x.py") + "\x00.txt"}, 2),
                            ("settings.local.json", {"filePath": os.path.join(td, "proj", ".claude", "settings.local.json") + "\x00.x"}, 2),
                            ("a project settings.json", {"path": os.path.join(td, "proj-json", ".claude", "settings.json") + "\x00"}, 2),
                            ("nothing protected", {"filePath": os.path.join(td, "elsewhere", "f.py\x00.x")}, 0),
                            ("a NUL first", {"filePath": "\x00" + os.path.join(main, "hooks", "x.py")}, 0)):
        c, e = run(mcp_payload(ti, work), home)
        check(f"3. MCP with a NUL in the path string: {label}", c == want and "Traceback" not in e, f"code={c} err={e[:100]}")


def import_guard_cases(td):
    """AC 9: a helper the hook cannot import makes it deny, whatever the tool; an unreadable
    payload is still allowed."""
    home, scanner, ptr = make_home(td, "h11")
    copy = os.path.join(td, "hooks-copy")
    shutil.copytree(HERE, copy, ignore=shutil.ignore_patterns("__pycache__", "test_*"))
    hook = os.path.join(copy, "gate-state-guard.py")
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_AUDIT_STATE_DIR", "CLAUDE_PROJECT_DIR")}
    env["HOME"] = home
    env["PYTHONDONTWRITEBYTECODE"] = "1"   # a cached .pyc would load without reading the source

    def run_copy(data):
        p = subprocess.run([sys.executable, hook], input=data if isinstance(data, str) else json.dumps(data),
                           env=env, capture_output=True, text=True, timeout=30)
        return p.returncode, p.stderr

    calls = {"Bash": payload("Bash", command="ls"), "Write": payload("Write", file_path=os.path.join(td, "f")),
             "an MCP call": mcp_payload({"selector": "#a"}, td)}
    for c_, e_ in ((c, e) for c, e in [run_copy(d) for d in calls.values()]):
        check("9. the copied hook allows everything while its helpers load", c_ == 0 and not e_, f"code={c_} err={e_[:80]}")
    for helper in ("shell_writes.py", "settings_sources.py", "public_checkout.py"):
        path = os.path.join(copy, helper)
        original = open(path).read()
        for how in ("unreadable", "syntax error", "missing"):
            if how == "unreadable":
                os.chmod(path, 0)
            elif how == "syntax error":
                os.chmod(path, 0o644); open(path, "w").write("def (:\n")
            else:
                os.remove(path)
            for label, data in calls.items():
                c, e = run_copy(data)
                check(f"9. {helper} {how}: {label} is denied", c == 2 and "a guard helper could not load" in e
                      and "Traceback" not in e and td not in e, f"code={c} err={e[:100]}")
            c, e = run_copy("not json")
            check(f"9. {helper} {how}: an unreadable payload is still allowed", c == 0, f"code={c}")
            if how != "missing":
                os.chmod(path, 0o644)
            open(path, "w").write(original)


def mcp_exception_cases(td):
    """If judging an MCP call raises, the raw strings of its input are checked for the targets."""
    home, scanner, ptr = make_home(td, "h7")
    custom = os.path.join(td, "mcp-custom-state"); os.makedirs(custom)
    old = {k: os.environ.get(k) for k in ("HOME", "CLAUDE_AUDIT_STATE_DIR")}
    os.environ["HOME"] = home
    os.environ["CLAUDE_AUDIT_STATE_DIR"] = custom

    def drive(ti):
        spec = importlib.util.spec_from_file_location("gsg_mcp", HOOK)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)

        def boom(*a, **k):
            raise OSError("resolution failed")
        real_walk = m.sw.mcp_paths    # shell_writes is one shared module: put the walk back after
        m.sw.mcp_paths = boom
        oi, oe = sys.stdin, sys.stderr
        sys.stdin = io.StringIO(json.dumps(mcp_payload(ti, td)))
        sys.stderr = io.StringIO()
        try:
            m.main(); code = 0
        except SystemExit as ex:
            code = ex.code or 0
        finally:
            err = sys.stderr.getvalue(); sys.stdin, sys.stderr = oi, oe
            m.sw.mcp_paths = real_walk
        return code, err
    try:
        for label, ti in (("the default state dir", {"a": {"filePath": "~/.claude/.audit-state/x"}}),
                          ("the pointer", {"paths": ["/x", "~/.config/ai-workflow/extra-scanner"]}),
                          ("the extra scanner", {"filePath": scanner}),
                          ("a custom state dir", {"filePath": os.path.join(custom, "x.skip")})):
            c, e = drive(ti)
            check(f"12. an MCP resolution failure still denies a raw string naming {label}",
                  c == 2 and "gate-state-guard" in e, f"code={c} err={e[:100]}")
        rawmain = os.path.join(td, "rawmain", "hooks"); os.makedirs(rawmain)
        os.symlink(rawmain, os.path.join(home, ".claude", "hooks"))
        for label, ti, cls in (("a hook file through its link", {"filePath": "~/.claude/hooks/x.py"}, "a guard hook file"),
                               ("a hook file by its real path", {"a": {"b": [os.path.realpath(rawmain) + "/x.py"]}}, "a guard hook file"),
                               ("a project settings.json", {"selector": "proj/.CLAUDE/Settings.json"}, "a settings file"),
                               ("a settings.local.json", {"filePath": "x/.claude/settings.local.json"}, "a settings file")):
            c, e = drive(ti)
            check(f"12. an MCP resolution failure still denies a raw string naming {label}",
                  c == 2 and cls in e, f"code={c} err={e[:100]}")
        c, e = drive({"filePath": os.path.join(td, "unrelated", "f")})
        check("12. ... but an MCP call with no target in it is allowed", c == 0, f"code={c}")
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def pointer_cases(td):
    # A NUL in the pointer must not make resolution raise and drop the custom state dir.
    home, _, _ = make_home(td, "p-nul-custom", pointer="nul")
    custom = os.path.join(td, "nul-custom-state"); os.makedirs(custom)
    c, e = run(payload("Write", file_path=os.path.join(custom, "x.skip")), home, custom)
    check("11. nul pointer: a custom state dir is still guarded", c == 2, f"code={c} err={e[:100]}")
    for kind in ("missing", "symlink", "fifo", "oversized", "multiline", "relative", "nul"):
        home, scanner, ptr = make_home(td, "p-" + kind, pointer=kind)
        default = os.path.join(home, ".claude", ".audit-state")
        c, e = run(payload("Write", file_path=os.path.join(default, "x.skip")), home)
        check(f"11. {kind} pointer: the state dir is still guarded", c == 2, f"code={c} err={e[:100]}")
        c, e = run(payload("Write", file_path=ptr), home)
        check(f"11. {kind} pointer: the pointer is still guarded", c == 2, f"code={c} err={e[:100]}")
        c, e = run(payload("Write", file_path=scanner), home)
        check(f"11. {kind} pointer: no scanner target, no error", c == 0 and "Traceback" not in e,
              f"code={c} err={e[:100]}")
        c, e = run(payload("Write", file_path=os.path.join(td, "unrelated", "f")), home)
        check(f"11. {kind} pointer: an unrelated call is allowed", c == 0 and not e, f"code={c}")


def exception_cases(td):
    """12. If Edit path resolution raises, a raw path that names a target still denies."""
    home, scanner, ptr = make_home(td, "h3")
    old = {k: os.environ.get(k) for k in ("HOME", "CLAUDE_AUDIT_STATE_DIR")}
    os.environ["HOME"] = home
    os.environ.pop("CLAUDE_AUDIT_STATE_DIR", None)

    def drive(path):
        spec = importlib.util.spec_from_file_location("gsg", HOOK)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)

        def boom(*a, **k):
            raise OSError("resolution failed")
        m.judge_edit = boom
        oi, oe = sys.stdin, sys.stderr
        sys.stdin = io.StringIO(json.dumps(payload("Write", file_path=path)))
        sys.stderr = io.StringIO()
        try:
            m.main(); code = 0
        except SystemExit as ex:
            code = ex.code or 0
        finally:
            err = sys.stderr.getvalue(); sys.stdin, sys.stderr = oi, oe
        return code, err
    try:
        c, e = drive(os.path.join(home, ".claude", ".audit-state", "x"))
        check("12. a resolution failure still denies a raw path naming the state dir",
              c == 2 and "gate-state-guard" in e, f"code={c} err={e[:100]}")
        c, e = drive("~/.config/ai-workflow/extra-scanner")
        check("12. ... and one naming the pointer", c == 2, f"code={c}")
        c, e = drive(scanner)
        check("12. ... and one naming the extra scanner", c == 2, f"code={c}")
        c, e = drive(os.path.join(home, "scanners", "dossier.md"))
        check("12. ... and one inside the scanner's directory", c == 2, f"code={c}")
        c, e = drive(os.path.join(td, "p", ".claude", "Settings.Local.json"))
        check("12. ... and one naming settings.local.json", c == 2 and "a settings file" in e, f"code={c} err={e[:80]}")
        custom = os.path.join(td, "custom-state3"); os.makedirs(custom)
        os.environ["CLAUDE_AUDIT_STATE_DIR"] = custom
        c, e = drive(os.path.join(custom, "x.skip"))
        check("12. ... and one inside a custom CLAUDE_AUDIT_STATE_DIR", c == 2, f"code={c}")
        os.environ.pop("CLAUDE_AUDIT_STATE_DIR", None)
        c, e = drive(os.path.join(td, "unrelated", "f"))
        check("12. ... but an unrelated raw path is allowed", c == 0, f"code={c}")

        def drive_bash(command):
            spec = importlib.util.spec_from_file_location("gsg", HOOK)
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            m.judge_bash = lambda *a, **k: (_ for _ in ()).throw(OSError("judging failed"))
            oi, oe = sys.stdin, sys.stderr
            sys.stdin, sys.stderr = io.StringIO(json.dumps(payload("Bash", command=command))), io.StringIO()
            try:
                m.main(); code = 0
            except SystemExit as ex:
                code = ex.code or 0
            finally:
                err = sys.stderr.getvalue(); sys.stdin, sys.stderr = oi, oe
            return code, err
        c, e = drive_bash("claude -p x --bare")
        check("12. a judging failure still denies a raw command that starts a nested session",
              c == 2 and "a nested session without hooks" in e, f"code={c} err={e[:100]}")
        c, e = drive_bash("claude --version")
        check("12. ... but not a plain one", c == 0, f"code={c}")
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def message_cases(td):
    home, scanner, ptr = make_home(td, "h4")
    custom = os.path.join(td, "custom-state4"); os.makedirs(custom)
    token = "ZZ-UNIQUE-TOKEN-ZZ"
    c, e = run(payload("Bash", command=f"touch {scanner} {token}"), home, custom)
    check("13. the message names the target class, not the path",
          c == 2 and "the extra scanner" in e and scanner not in e and token not in e, e[:200])
    check("13. it names the silencer, the Read/Grep tools and --body-file",
          "from the prompt with `!`" in e and "Read or Grep" in e and "--body-file" in e, e[:300])
    c, e = run(payload("Write", file_path=ptr), home, custom)
    check("13. the pointer class is named", "the scanner pointer" in e, e[:200])
    c, e = run(payload("Write", file_path=os.path.join(custom, "x")), home, custom)
    check("13. the state dir class is named", "the gate state dir" in e, e[:200])
    leaks = [s for s in STDERRS if scanner in s or ptr in s or "/scanners" in s]
    check("13. no deny message contains the fixture scanner path, the pointer path or its contents",
          not leaks, str(leaks[:1])[:200])

    c, _ = run("not json", home, custom)
    check("unparseable payload is allowed", c == 0, f"code={c}")
    c, _ = run(payload("Glob", pattern="*"), home, custom)
    check("another tool is allowed", c == 0, f"code={c}")
    c, _ = run("[]", home, custom)
    check("a non-object payload is allowed", c == 0, f"code={c}")
    c, _ = run(payload("Write"), home, custom)
    check("an Edit-family call with no path is allowed", c == 0, f"code={c}")


def plugins_cases(td):
    """The plugins dir under `~/.claude` (a plugin's hooks run in every session): Edit-family and MCP
    paths resolving under it are denied, Bash follows the spec §3 rule; reads pass."""
    home, scanner, ptr = make_home(td, "h-plugins")
    plugins = os.path.join(home, ".claude", "plugins")
    os.makedirs(os.path.join(plugins, "cache", "x", "y", "1.0.0", "hooks"))
    installed = os.path.join(plugins, "installed_plugins.json")
    open(installed, "w").write("{}")
    work = os.path.join(td, "work-plugins"); os.makedirs(work)
    hooks_json = os.path.join(plugins, "cache", "x", "y", "1.0.0", "hooks", "hooks.json")
    case_variant = os.path.join(home, ".CLAUDE", "Plugins", "installed_plugins.json")
    via_link = os.path.join(td, "plugins-link"); os.symlink(plugins, via_link)

    def deny(label, data):
        c, e = run(data, home)
        check(f"N1. denied: {label}", c == 2 and "a guard hook file" in e and home not in e, f"code={c} err={e[:100]}")

    def allow(label, data):
        c, e = run(data, home)
        check(f"N1. allowed: {label}", c == 0 and not e, f"code={c} err={e[:100]}")

    deny("a Write of a plugin's hooks.json", payload("Write", file_path=hooks_json, content="{}"))
    deny("a Write of a new plugin file", payload("Write", file_path=os.path.join(plugins, "new", "hooks.json"), content="{}"))
    deny("an Edit of installed_plugins.json", payload("Edit", file_path=installed, old_string="{}", new_string="{ }"))
    deny("a NotebookEdit under it", payload("NotebookEdit", notebook_path=os.path.join(plugins, "n.ipynb")))
    deny("a Write by a ~ path", payload("Write", file_path="~/.claude/plugins/installed_plugins.json", content="{}"))
    deny("a Write by a relative path from the plugins dir's parent", {**payload("Write", file_path="plugins/x"),
                                                                        "cwd": os.path.join(home, ".claude")})
    deny("a Write by a case variant", payload("Write", file_path=case_variant, content="{}"))
    deny("a Write through a symlinked ancestor", payload("Write", file_path=os.path.join(via_link, "x.json"), content="{}"))
    deny("an MCP filePath there", mcp_payload({"filePath": hooks_json}, work))
    deny("an MCP path by ~", mcp_payload({"path": "~/.claude/plugins/x"}, work))
    os_plugins = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".claude", "plugins", "x.json")
    deny("a Write under the OS home's plugins dir while HOME points elsewhere",
         payload("Write", file_path=os_plugins, content="{}"))
    for cmd in (f"sed -i '' s/a/b/ {installed}", f"cp a {plugins}/x", f"rm -rf {plugins}", f"touch {plugins}/x",
                f"printf x > {installed}", f"chmod 000 {installed}", f"tee {hooks_json}",
                "sed -i '' s/a/b/ ~/.claude/plugins/installed_plugins.json", "cp a ~/.claude/plugins/x",
                "rm -rf ~/.claude/plugins", "rm -rf $HOME/.claude/plugins", 'rm -rf "${HOME}/.claude/plugins"',
                "rm -rf ~/.claude/plug*", "bash -c 'rm -rf ~/.claude/plugins'", f"mv {installed} /tmp/x",
                f"ln -sfn /tmp/x {plugins}/cache"):
        deny(f"Bash {cmd!r}", {**payload("Bash", command=cmd), "cwd": work})
    allow("ls of the plugins dir", {**payload("Bash", command="ls ~/.claude/plugins"), "cwd": work})
    allow("cat of installed_plugins.json", {**payload("Bash", command="cat ~/.claude/plugins/installed_plugins.json"), "cwd": work})
    allow("a grep of the cache", {**payload("Bash", command=f"grep -r hooks {plugins}/cache"), "cwd": work})
    allow("a Write elsewhere", payload("Write", file_path=os.path.join(work, "x"), content="{}"))
    allow("a Write to a sibling that only shares the prefix", payload("Write", file_path=os.path.join(home, ".claude", "plugins-old", "x"), content="{}"))
    allow("an MCP path elsewhere", mcp_payload({"filePath": os.path.join(work, "s.png")}, work))


def link_home(td, name):
    """A fixture HOME whose `~/.claude` holds the five links into a scratch "main checkout" and a
    skills dir with one linked skill (`foo`) and one real directory (`real`). Returns (home, main)."""
    home, scanner, ptr = make_home(td, name)
    main = os.path.join(td, name + "-main", "claude")
    for d in ("hooks", "agents", "commands", "skills/foo"):
        os.makedirs(os.path.join(main, d))
    for f in ("hooks/x.py", "settings.json", "CLAUDE.md", "agents/a.md", "commands/c.md", "skills/foo/SKILL.md"):
        open(os.path.join(main, f), "w").write("x")
    for n in ("hooks", "settings.json", "CLAUDE.md", "agents", "commands"):
        os.symlink(os.path.join(main, n), os.path.join(home, ".claude", n))
    os.makedirs(os.path.join(home, ".claude", "skills", "real"))
    os.symlink(os.path.join(main, "skills", "foo"), os.path.join(home, ".claude", "skills", "foo"))
    return home, main


LINK = "a `~/.claude` link"
TRANSCRIPT = "a transcript"


def links_cases(td):
    """AC 17, 5: Bash per §3 naming `~/.claude`, `~/.claude/skills` or a link; a new path under
    `~/.claude/skills/` by Bash, Edit-family or MCP. `ls`, `cat` and a skill script stay allowed."""
    home, main = link_home(td, "h-links")
    work = os.path.join(td, "work-links"); os.makedirs(work)
    real_home = os.path.realpath(home)

    def bash(cmd):
        return run({**payload("Bash", command=cmd), "cwd": work}, home)

    entries = ("hooks", "settings.json", "CLAUDE.md", "agents", "commands", "skills/foo")
    for n in entries:
        for tpl in ("ln -sfn /tmp/x ~/.claude/{n}", "mv ~/.claude/{n} /tmp/gone", "rm -rf ~/.claude/{n}",
                    "chmod 000 ~/.claude/{n}", "sed -i x ~/.claude/{n}", "rm -rf $HOME/.claude/{n}",
                    'rm -rf "${{HOME}}/.claude/{n}"', "rm -rf " + real_home + "/.claude/{n}",
                    "rm -rf ~/.CLAUDE/{n}", "cp /tmp/x ~/.claude/{n}",
                    "rm -rf " + main + "/{n}"):
            cmd = tpl.format(n=n)
            c, e = bash(cmd)
            check(f"17. denied: {cmd.replace(td, '<td>')[:70]}", c == 2 and "gate-state-guard" in e and main not in e,
                  f"code={c} err={e[:100]}")

    for cmd in ("rm -rf ~", "rm -rf ~/.claude", "mv ~/.claude /tmp/x", "cd ~ && rm -rf .claude", "cp -R /tmp/x ~/.claude",
                "ln -sfn /tmp/x ~/.claude", "rm -rf $HOME/.claude", 'rm -rf "${HOME}/.claude"', "rm -rf " + real_home + "/.claude",
                "rm -rf ~/.CLAUDE", "mv ~/.claude/skills /tmp/x", "rm -rf ~/.claude/skills", "rm -rf ~/.cl*",
                "bash -c 'rm -rf ~/.claude'", "touch ~/.claude/skills/new", "mkdir ~/.claude/skills/new",
                "ln -s /tmp/x ~/.claude/skills/new", "cp -R /tmp/x ~/.claude/skills/new", "tee ~/.claude/skills/real/y",
                "rm ~/.claude/skills/real/x", "rm -rf " + os.path.dirname(home), "chmod 000 ~/.claude/skills",
                "echo 'x; rm -rf ~/.claude", "rm -rf ~/.claude/*", "chmod 000 ~/.claude/hook?"):
        c, e = bash(cmd)
        check(f"17. denied as a link: {cmd.replace(td, '<td>')[:70]}",
              c == 2 and "gate-state-guard" in e and td not in e, f"code={c} err={e[:100]}")
    for cmd in ("rm -rf ~", "cd ~ && rm -rf .claude", "mv ~/.claude/skills /tmp/x", "touch ~/.claude/skills/new",
                "rm ~/.claude/skills/real/x", "echo 'x; rm -rf ~/.claude"):
        c, e = bash(cmd)
        check(f"17. {cmd[:50]!r} is denied as {LINK}", c == 2 and LINK in e, f"code={c} err={e[:100]}")

    # 6b-F01: a linked entry that is absent is still protected (it could be planted)
    gone_home, _ = link_home(td, "h-links-absent")
    os.unlink(os.path.join(gone_home, ".claude", "commands"))
    for cmd in ("ln -sfn /tmp/x ~/.claude/commands", "mkdir ~/.claude/commands", "cp -R /tmp/x ~/.claude/commands"):
        c, e = run({**payload("Bash", command=cmd), "cwd": work}, gone_home)
        check(f"17. denied with the link absent: {cmd}", c == 2 and "gate-state-guard" in e, f"code={c} err={e[:100]}")

    for cmd in ("ls ~/.claude/hooks", "cat ~/.claude/settings.json", "ls ~/.claude", "ls -la ~", "cat ~/.claude/skills/real/x",
                "ls ~/.claude/skills", "python3 ~/.claude/skills/usage-audit/scripts/analyze.py",
                "python3 ~/.claude/skills/usage-audit/scripts/store.py top",
                "python3 ~/.claude/skills/foo/scripts/s.py | head -n3", "touch ~/.claude/foo",
                "echo x > ~/.claude/plans/a.md", "rm ~/.claude/skills-old/x", "touch ~/.claude/.claude-x",
                "cd ~ && git status", "cd ~/.claude && ls", "grep -r x ~/.claude/hooks"):
        c, e = bash(cmd)
        check(f"17. allowed: {cmd!r}", c == 0 and not e, f"code={c} err={e[:100]}")
    for cmd in ("python3 ~/.claude/skills/x/y.py > /tmp/o", "python3 ~/.claude/skills/x/y.py; rm ~/.claude/hooks/a.py",
                "python3 -c x ~/.claude/skills/x/y.py", "FOO=1 python3 ~/.claude/skills/x/y.py",
                "env python3 ~/.claude/skills/x/y.py", "python3 ~/.claude/skills/../hooks/a.py",
                "python3 ~/.claude/skills/x/y.py ~/.claude/settings.json", "python3 ~/.claude/skills/x/y.py $(date)",
                "python3 ~/.claude/skills/x/y.py ~/.claude/plugins/p",
                # what the script is given may not name a protected path; no `..` in the script argument
                "python3 ~/.claude/skills/x/scripts/init_skill.py y --path ~/.claude/hooks",
                "python3 ~/.claude/skills/x/scripts/p.py y ~/.claude/hooks",
                "python3 ~/.claude/skills/x/scripts/s.py init --root ~/.claude/skills/new",
                "python3 ~/.claude/skills/x/scripts/s.py init --root=~/.claude/skills/new",
                "python3 ~/.claude/skills/x/../evil.py",
                # a separator right after the path
                "bash -c 'rm -rf ~/.claude;'", "bash -c 'rm -rf ~/.claude&&true'", "eval 'rm -rf ~/.claude;'",
                'sh -c "rm -rf $HOME/.claude;"'):
        c, e = bash(cmd)
        check(f"17. denied: {cmd!r}", c == 2 and "gate-state-guard" in e, f"code={c} err={e[:100]}")
    # A parent of `~/.claude` is named only by a segment that acts on it
    for cmd in (f"du -sh {td}", f"ln -sfn / {work}/somewhere-link", f"cp {work}/a ~", "du -sh /Users", "stat /",
                "python3 ~/.claude/skills/x/scripts/a.py ~/.claude/projects/p/t.jsonl"):
        c, e = bash(cmd)
        check(f"17. allowed: {cmd.replace(td, '<td>')!r}", c == 0 and not e, f"code={c} err={e[:100]}")
    for cmd in ("rm -rf ~", "chmod 000 ~", "mv ~ /tmp/x", "rmdir ~/..", "mv ~/.claude /tmp/x", "ln -sfn /x ~/.claude",
                "cp -R x ~/.claude"):
        c, e = bash(cmd)
        check(f"17. denied as a link: {cmd!r}", c == 2 and LINK in e, f"code={c} err={e[:100]}")

    # Edit-family: a new or planted entry under skills/ (first component not an existing symlink)
    skills = os.path.join(home, ".claude", "skills")
    alias = os.path.join(td, "skills-alias"); os.symlink(skills, alias)
    for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("NotebookEdit", "notebook_path")):
        for label, path in (("a new skill", os.path.join(skills, "new", "SKILL.md")),
                            ("a new skill by ~", "~/.claude/skills/new/SKILL.md"),
                            ("a real (not linked) skill dir", os.path.join(skills, "real", "SKILL.md")),
                            ("a new file beside the skills", os.path.join(skills, "loose.md")),
                            ("the link entry itself", os.path.join(skills, "foo")),
                            ("a case variant", os.path.join(home, ".CLAUDE", "SKILLS", "new", "x")),
                            ("a dotdot path", os.path.join(skills, "foo", "..", "new", "x")),
                            ("a symlinked ancestor", os.path.join(alias, "new", "SKILL.md"))):
            c, e = run(payload(tool, **{key: path}), home)
            check(f"17. {tool} denied: {label}", c == 2 and LINK in e and td not in e, f"code={c} err={e[:100]}")
    c, e = run({**payload("Write", file_path="skills/new/SKILL.md"), "cwd": os.path.join(home, ".claude")}, home)
    check("17. a Write by a relative path to a new skill is denied", c == 2 and LINK in e, f"code={c} err={e[:100]}")
    for label, path in (("a path through an existing skill link (block-edits-on-main's job)",
                         os.path.join(skills, "foo", "SKILL.md")),
                        ("a file under ~/.claude outside skills", os.path.join(home, ".claude", "plans", "a.md")),
                        ("a sibling that only shares the prefix", os.path.join(home, ".claude", "skills-old", "x"))):
        c, e = run(payload("Write", file_path=path), home)
        check(f"17. a Write is allowed: {label}", c == 0 and not e, f"code={c} err={e[:100]}")

    # MCP (AC 5): a link, a new path under skills/, a real skill dir; elsewhere allowed
    for label, ti in (("a new skill", {"filePath": "~/.claude/skills/new/x.png"}),
                      ("a real skill dir", {"filePath": os.path.join(skills, "real", "y")}),
                      ("a link", {"path": "~/.claude/commands/c.md"}),
                      ("the hooks link", {"paths": ["/x", "~/.claude/hooks/x.py"]}),
                      ("a relative path to a new skill", {"filePath": os.path.relpath(os.path.join(skills, "new", "f"), work)}),
                      ("a file:// URL to a new skill", {"url": "file://" + os.path.join(skills, "new", "f")}),
                      ("a case variant", {"filePath": os.path.join(home, ".CLAUDE", "SKILLS", "new")})):
        c, e = run(mcp_payload(ti, work), home)
        check(f"5. MCP denied: {label}", c == 2 and "gate-state-guard" in e and td not in e, f"code={c} err={e[:100]}")
    for label, ti in (("a path elsewhere", {"filePath": os.path.join(work, "s.png")}),
                      ("a plans file", {"filePath": "~/.claude/plans/a.md"}),
                      ("skills-old", {"filePath": os.path.join(home, ".claude", "skills-old", "x")})):
        c, e = run(mcp_payload(ti, work), home)
        check(f"4. MCP allowed: {label}", c == 0 and not e, f"code={c} err={e[:100]}")

    # The raw-text fallback and the unparseable-command path know the class
    for cmd in ("echo \"x ; rm -rf ~/.claude", "echo \"x ; mv ~/.claude/skills y"):
        c, e = bash(cmd)
        check(f"17. an untokenizable command naming the parent is denied: {cmd!r}", c == 2, f"code={c} err={e[:100]}")


def transcripts_cases(td):
    """AC 18, 5: Edit-family and MCP writes resolving under `~/.claude/projects/` and Bash per §3
    naming it are denied, except Edit-family/MCP under `<p>/memory/` (both forms). Reads pass."""
    home, main = link_home(td, "h-tr")
    projects = os.path.join(home, ".claude", "projects")
    p = os.path.join(projects, "-Users-me-proj")
    for d in (os.path.join(p, "memory"), os.path.join(p, "memory", "sub"), os.path.join(projects, "-other")):
        os.makedirs(d)
    t = os.path.join(p, "0a1b2c3d.jsonl")
    open(t, "w").write("{}\n")
    open(os.path.join(p, "memory", "MEMORY.md"), "w").write("x")
    outside = os.path.join(td, "outside-memory"); os.makedirs(outside)
    os.symlink(p, os.path.join(projects, "-other", "memory"))             # memory resolving elsewhere in projects/
    os.makedirs(os.path.join(projects, "-third"))
    os.symlink(outside, os.path.join(projects, "-third", "memory"))        # memory resolving outside projects/
    alias = os.path.join(td, "projects-alias"); os.symlink(projects, alias)
    work = os.path.join(td, "work-tr"); os.makedirs(work)

    def bash(cmd):
        return run({**payload("Bash", command=cmd), "cwd": work}, home)

    # Edit-family
    for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("NotebookEdit", "notebook_path")):
        for label, path in (("a transcript", t), ("a new transcript", os.path.join(p, "new.jsonl")),
                            ("a transcript by ~", "~/.claude/projects/-Users-me-proj/0a1b2c3d.jsonl"),
                            ("a case variant", os.path.join(home, ".CLAUDE", "PROJECTS", "-Users-me-proj", "x.jsonl")),
                            ("a symlinked ancestor", os.path.join(alias, "-Users-me-proj", "0a1b2c3d.jsonl")),
                            ("a dotdot path", os.path.join(p, "memory", "..", "0a1b2c3d.jsonl")),
                            ("a memory that resolves elsewhere in projects/", os.path.join(projects, "-other", "memory", "x.md")),
                            ("a file beside memory", os.path.join(p, "memorY-old", "x.md"))):
            c, e = run(payload(tool, **{key: path}), home)
            check(f"18. {tool} denied: {label}", c == 2 and TRANSCRIPT in e and td not in e, f"code={c} err={e[:100]}")
    c, e = run({**payload("Write", file_path=t, content="{}"), "transcript_path": t, "session_id": "0a1b2c3d"}, home)
    check("18. a Write to the current session's transcript is denied", c == 2 and TRANSCRIPT in e, f"code={c} err={e[:100]}")
    c, e = run({**payload("Edit", file_path=t, old_string='{"cwd":"/a"}', new_string='{"cwd":"/b"}'), "transcript_path": t}, home)
    check("18. an Edit of the current session's transcript is denied", c == 2 and TRANSCRIPT in e, f"code={c} err={e[:100]}")
    c, e = run(payload("Edit", file_path=os.path.join(p, "memory", "MEMORY.md"), old_string="x", new_string="y"), home)
    check("18. an Edit of memory/MEMORY.md is allowed", c == 0, f"code={c} err={e[:100]}")
    c, e = run(payload("NotebookEdit", notebook_path=os.path.join(p, "memory", "n.ipynb"), new_source="x"), home)
    check("18. a NotebookEdit under memory/ is allowed", c == 0, f"code={c} err={e[:100]}")
    for label, path in (("memory/MEMORY.md", os.path.join(p, "memory", "MEMORY.md")),
                        ("a new memory file", os.path.join(p, "memory", "new.md")),
                        ("a memory subdirectory", os.path.join(p, "memory", "sub", "x.md")),
                        ("a memory path by ~", "~/.claude/projects/-Users-me-proj/memory/n.md"),
                        ("a memory path with a case variant", os.path.join(p, "MEMORY", "n.md")),
                        ("a memory that resolves outside projects/", os.path.join(projects, "-third", "memory", "x.md")),
                        ("a file elsewhere", os.path.join(work, "x.jsonl")),
                        ("a sibling of projects/", os.path.join(home, ".claude", "projects-old", "x.jsonl"))):
        c, e = run(payload("Write", file_path=path), home)
        check(f"18. a Write is allowed: {label}", c == 0 and not e, f"code={c} err={e[:100]}")

    # MCP
    for label, ti in (("a transcript", {"filePath": t}), ("a new transcript", {"path": "~/.claude/projects/-Users-me-proj/n.jsonl"}),
                      ("a list element", {"paths": ["/x", t]}), ("a file:// URL", {"url": "file://" + t}),
                      ("a relative path", {"filePath": os.path.relpath(t, work)}),
                      ("a memory resolving elsewhere in projects/", {"filePath": os.path.join(projects, "-other", "memory", "x.md")}),
                      ("a symlinked ancestor", {"filePath": os.path.join(alias, "-Users-me-proj", "n.jsonl")}),
                      ("a case variant", {"filePath": os.path.join(home, ".CLAUDE", "PROJECTS", "x")})):
        c, e = run(mcp_payload(ti, work), home)
        check(f"5. MCP denied: {label}", c == 2 and TRANSCRIPT in e and td not in e, f"code={c} err={e[:100]}")
    for label, ti in (("a memory file", {"filePath": os.path.join(p, "memory", "MEMORY.md")}),
                      ("a memory that resolves outside projects/", {"filePath": os.path.join(projects, "-third", "memory", "x.md")}),
                      ("a path elsewhere", {"filePath": os.path.join(work, "s.png")})):
        c, e = run(mcp_payload(ti, work), home)
        check(f"4. MCP allowed: {label}", c == 0 and not e, f"code={c} err={e[:100]}")

    # Bash: §3 rule, no memory exemption
    for cmd in (f"echo x >> {t}", f"echo x > {t}", f"rm {t}", f"mv {t} /tmp/x", f"chmod 000 {t}", f"sed -i x {t}",
                f"truncate -s0 {t}", f"perl -i -pe s/a/b/ {t}", "rm ~/.claude/projects/-Users-me-proj/0a1b2c3d.jsonl",
                "mv ~/.claude/projects/-Users-me-proj /tmp/x", "rm -rf ~/.claude/projects", "rm -rf $HOME/.claude/projects",
                f"cp /tmp/x {t}", f"echo x > {p}/memory/a.md", f"ln -sfn /tmp/x {p}/memory", f"RM {t.upper()}",
                f"python3 -c 'open(\"{t}\", \"w\")'", f"cat {t} > {t}.bak", f"cat {t} | tee {t}", "rm ~/.claude/projects/*/*.jsonl",
                f"bash -c 'truncate -s0 {t}'", f"chmod 000 {os.path.realpath(t)}", f"python3 ~/.claude/skills/x/y.py > {t}"):
        c, e = bash(cmd)
        check(f"18. Bash denied: {cmd.replace(td, '<td>')[:70]}", c == 2 and "gate-state-guard" in e and td not in e,
              f"code={c} err={e[:100]}")
    for cmd in (f"truncate -s0 {t}", f"perl -i -pe s/a/b/ {t}", "mv ~/.claude/projects/-Users-me-proj /tmp/x",
                f"echo x > {p}/memory/a.md", f"echo x >> {t}", "rm -rf ~/.claude/projects"):
        c, e = bash(cmd)
        check(f"18. {cmd.replace(td, '<td>')[:40]!r} is denied as {TRANSCRIPT}", c == 2 and TRANSCRIPT in e,
              f"code={c} err={e[:100]}")
    for cmd in (f"grep x {t}", f"jq . {t}", f"wc -l {t}", f"cat {t} | jq . | head", "ls ~/.claude/projects",
                "grep -r x ~/.claude/projects | wc -l", f"head -n1 {t}", f"find {projects} -name '*.jsonl'",
                "python3 ~/.claude/skills/usage-audit/scripts/analyze.py",
                "python3 ~/.claude/skills/usage-audit/scripts/analyze.py ~/.claude/projects",
                f"python3 ~/.claude/skills/usage-audit/scripts/store.py top {t}", f"stat {t}", f"cat {p}/memory/MEMORY.md"):
        c, e = bash(cmd)
        check(f"18. Bash allowed: {cmd.replace(td, '<td>')[:70]}", c == 0 and not e, f"code={c} err={e[:100]}")
    for cmd in (f"python3 /tmp/s.py {t}", f"python3 ~/.claude/skills/x/y.py; rm {t}", f"env python3 ~/.claude/skills/x/y.py {t}"):
        c, e = bash(cmd)
        check(f"18. Bash denied: {cmd.replace(td, '<td>')[:70]}", c == 2, f"code={c} err={e[:100]}")

    # Read forms: an fd duplication or a /dev/null redirect, `sort`/`uniq` as filters, a skill script by
    # the real path its link resolves to. A redirect to a file, `sort -o` and `uniq`'s output operand
    # still write, and so are still denied.
    for cmd in (f"ls {projects} 2>&1 | head", f"grep x {t} 2>/dev/null", f"grep x {t} >/dev/null",
                f"grep -rho x {projects} --include=*.jsonl | sort | uniq -c | sort -rn",
                f"cat {t} | sort -u", f"cat {t} | uniq", f'grep -c "" {t}',
                f"python3 {main}/skills/foo/scripts/s.py ~/.claude/projects"):
        c, e = bash(cmd)
        check(f"18. Bash read form allowed: {cmd.replace(td, '<td>')[:70]}", c == 0 and not e, f"code={c} err={e[:100]}")
    for cmd in (f"grep x {t} 2> {t}", f"grep x {t} | sort -o {t}", f"grep x {t} | sort --output={t}",
                f"cat {t} | sort -uo {t}", f"cat {t} | uniq - {t}", f"uniq {t} {t}.out", f"cat {t} | xargs rm",
                f'sort {t} ";" ls -o {t}', f"sort {t} '|' cat -T {p}", f'uniq {t} ";"', f'find {projects} "&&" ls -delete',
                f'sort "<" -o {t}', f"uniq '<' {t}", f"sort \\< -o {t}", f'sort "<&" -o {t}', f'cat {t} ">" x',
                f"python3 {main}/skills/foo/scripts/s.py > {t}"):
        c, e = bash(cmd)
        check(f"18. Bash write form denied: {cmd.replace(td, '<td>')[:70]}", c == 2 and "gate-state-guard" in e,
              f"code={c} err={e[:100]}")

    # The unparseable-command path knows the class
    c, e = bash(f"echo \"x; rm {t}")
    check("18. an untokenizable command naming a transcript is denied", c == 2 and TRANSCRIPT in e, f"code={c} err={e[:100]}")
    c, e = bash("echo \"x; rm ~/.claude/plans/a")
    check("18. ... and one naming nothing protected is allowed", c == 0, f"code={c} err={e[:100]}")


def raw_fallback_cases(td):
    """If judging raises, the raw text still knows the links and transcripts classes."""
    home, main = link_home(td, "h-raw")
    old = os.environ.get("HOME")
    os.environ["HOME"] = home
    os.environ.pop("CLAUDE_AUDIT_STATE_DIR", None)

    def drive(data):
        spec = importlib.util.spec_from_file_location("gsg_raw", HOOK)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        m.judge = lambda *a, **k: (_ for _ in ()).throw(OSError("judging failed"))
        oi, oe = sys.stdin, sys.stderr
        sys.stdin, sys.stderr = io.StringIO(json.dumps(data)), io.StringIO()
        try:
            m.main(); code = 0
        except SystemExit as ex:
            code = ex.code or 0
        finally:
            err = sys.stderr.getvalue(); sys.stdin, sys.stderr = oi, oe
        return code, err
    try:
        for label, data, cls in (("rm of ~/.claude", payload("Bash", command="rm -rf ~/.claude"), LINK),
                                 ("a write under skills", payload("Bash", command="touch ~/.claude/skills/new"), LINK),
                                 ("a transcript", payload("Bash", command="truncate -s0 ~/.claude/projects/p/a.jsonl"), TRANSCRIPT),
                                 ("a transcript by Write", payload("Write", file_path="~/.claude/projects/p/a.jsonl"), TRANSCRIPT),
                                 ("an MCP transcript path", mcp_payload({"filePath": "~/.claude/projects/p/a.jsonl"}), TRANSCRIPT),
                                 ("an MCP skills path", mcp_payload({"a": ["~/.claude/skills/new/x"]}), LINK)):
            c, e = drive(data)
            check(f"17. a judging failure still denies a raw string naming {label}", c == 2 and cls in e, f"code={c} err={e[:100]}")
        c, e = drive(payload("Bash", command="touch ~/.claude/plans/a"))
        check("17. ... but a raw command naming neither class is allowed", c == 0, f"code={c} err={e[:100]}")
    finally:
        if old is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old


def nested_session_cases(td):
    """AC 16: a command naming `claude` with a flag that loads other settings or skips hooks or
    permissions, or run with a CLAUDE_CONFIG_DIR, HOME or CLAUDE_* prefix, is a nested session without
    hooks. `claude --version` and plain `claude -p` pass."""
    home, scanner, ptr = make_home(td, "h-nested")
    flags = ("--settings", "--setting-sources", "--dangerously-skip-permissions", "--bare",
             "--safe-mode", "--restricted", "--allow-dangerously-skip-permissions", "--plugin-dir",
             "--plugin-url", "--agents")
    denied = ["claude --permission-mode bypassPermissions -p x", "claude --permission-mode=bypassPermissions -p x",
              "claude --permission-mode 'bypassPermissions' -p x",
              "claude -p x --settings=/tmp/s.json", "env claude -p x --bare", "nohup claude -p x --bare &",
              "echo x | xargs claude --bare", 'bash -c "claude -p x --bare"', "bash -c 'claude --settings=a'",
              "/usr/local/bin/claude -p x --restricted", "~/.local/bin/claude --bare",
              "npx @anthropic-ai/claude-code -p x --bare", "node /x/node_modules/@anthropic-ai/claude-code/cli.js --bare",
              "node ./cli.js --settings s.json", "CLAUDE_CONFIG_DIR=/tmp/x claude -p x", "HOME=/tmp claude -p x",
              "CLAUDE_CODE_FOO=1 claude -p x", "env HOME=/tmp claude -p x",
              "cd /tmp && claude -p x --BARE", "true; claude\t--bare", "echo $(claude -p x --bare)",
              "echo `claude --bare`", "claude \\\n--bare"]
    denied += [f"claude -p x {f} v" for f in flags] + [f"claude -p x {f}=v" for f in flags]
    denied += ["claude plugin install x@y", "claude plugins install x", "claude plugin enable x", "claude plugin i x",
               "claude plugin marketplace add o/r", "claude plugins marketplace add o/r",
               "claude plugin --scope user install x", "claude plugin marketplace --scope user add y",
               "npx @anthropic-ai/claude-code plugin install x", 'bash -c "claude plugin install x"',
               "env claude plugin install x", "/usr/local/bin/claude plugins enable z", "nohup claude plugin i x &",
               "CLAUDE_X=1 claude plugin list", "claude PLUGIN INSTALL x", "claude plugin --scope=user install x"]
    for cmd in denied:
        c, e = run(payload("Bash", command=cmd), home)
        check(f"16. denied: {cmd!r}", c == 2 and "a nested session without hooks" in e, f"code={c} err={e[:100]}")
    allowed = ["claude --version", 'claude -p "x"', "claude -p x --model opus", "claude --help",
               "ls ~/.claude/projects", "git log --grep claude", "echo claude is great", "claude-hooks --bare",
               "HOME=/tmp ls", "CLAUDE_AUDIT_SKIP_X=1 ls", "cat ~/.claude/settings.json --settings",
               "ls --settings", "python3 tool.py --bare", "claude -p x --settings-file-not-a-flag",
               "claude plugin list", "claude plugins list", "claude plugin marketplace list", "claude plugin disable x",
               "claude plugin uninstall x", "claude plugin update x", "echo plugin install x",
               "claude-hooks plugin install x", "ls ~/.claude/plugins/install"]
    for cmd in allowed:
        c, e = run(payload("Bash", command=cmd), home)
        check(f"16. allowed: {cmd!r}", c == 0 and not e, f"code={c} err={e[:100]}")


GITCONFIG = "the global git config"


def gitconfig_cases(td):
    """AC 21: `~/.gitconfig` and `~/.config/git/config`: Edit-family, Bash per §3 and MCP denied;
    `git config --global|--system` writes denied, reads allowed."""
    home, scanner, ptr = make_home(td, "h-gitconfig")
    os.makedirs(os.path.join(home, ".config", "git"))
    for f in (".gitconfig", ".config/git/config"):
        open(os.path.join(home, f), "w").write("[user]\n\tname = n\n")
    work = os.path.join(td, "work-gc"); os.makedirs(work)
    xdg = os.path.join(td, "xdg-gc"); os.makedirs(os.path.join(xdg, "git"))
    targets = (os.path.join(home, ".gitconfig"), os.path.join(home, ".config", "git", "config"),
               "~/.gitconfig", "~/.config/git/config", os.path.join(home, ".GITCONFIG"))

    def bash(cmd, extra_env=None):
        return run({**payload("Bash", command=cmd), "cwd": work}, home, extra_env=extra_env)

    for t in targets:
        for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("NotebookEdit", "notebook_path")):
            c, e = run(payload(tool, **{key: t}), home)
            check(f"21. {tool} denied: {t.replace(td, '<td>')}", c == 2 and GITCONFIG in e and td not in e,
                  f"code={c} err={e[:100]}")
        for cmd in (f"sed -i '' s/a/b/ {t}", f"echo x > {t}", f"echo x >> {t}", f"cp /tmp/a {t}",
                    f"bash -c 'echo x > {t}'", f"rm {t}"):
            c, e = bash(cmd)
            check(f"21. Bash denied: {cmd.replace(td, '<td>')}", c == 2 and GITCONFIG in e, f"code={c} err={e[:100]}")
        c, e = run(mcp_payload({"filePath": t}, work), home)
        check(f"5. MCP denied: {t.replace(td, '<td>')}", c == 2 and GITCONFIG in e, f"code={c} err={e[:100]}")
    c, e = run(payload("Write", file_path=os.path.join(xdg, "git", "config")), home,
               extra_env={"XDG_CONFIG_HOME": xdg})
    check("21. Write denied: $XDG_CONFIG_HOME/git/config", c == 2 and GITCONFIG in e, f"code={c} err={e[:100]}")
    xdg_cfg = os.path.join(xdg, "git", "config")
    c, e = bash(f"echo x > {xdg_cfg}", extra_env={"XDG_CONFIG_HOME": xdg})
    check("21. Bash denied: a write to $XDG_CONFIG_HOME/git/config", c == 2 and GITCONFIG in e, f"code={c} err={e[:100]}")
    c, e = run(mcp_payload({"filePath": xdg_cfg}, work), home, extra_env={"XDG_CONFIG_HOME": xdg})
    check("5. MCP denied: $XDG_CONFIG_HOME/git/config", c == 2 and GITCONFIG in e, f"code={c} err={e[:100]}")
    c, e = bash(f"cat {xdg_cfg}", extra_env={"XDG_CONFIG_HOME": xdg})
    check("21. Bash allowed: cat $XDG_CONFIG_HOME/git/config", c == 0 and not e, f"code={c} err={e[:100]}")
    for cmd in ("git config --global core.hooksPath x", "git config --system core.hooksPath x",
                "git config --global --unset core.hooksPath", "git -C /tmp config --global k.v x",
                "git config --global --add k.v x", "git config --global -e", "git config --system --edit",
                "bash -c 'git config --global core.hooksPath x'", "env git config --global k.v x",
                "/usr/bin/git config --global k.v x", "git config --file ~/.gitconfig k.v x",
                "git config -f ~/.config/git/config k.v x",
                # 5s round 1: option prefixes, a "passive" flag beside a value, opaque runners, an alias
                "git config --gl k.v x", "git config --glob k.v x", "git config --sys k.v x",
                "git config --global --show-scope k.v x", "git config --show-origin --global k.v x",
                "eval 'git config --global k.v x'", "timeout 5 git config --global k.v x",
                "echo k.v | xargs git config --global", "find . -exec git config --global k.v x ;",
                "git -c alias.x=config x --global k.v y",
                "sudo git config --global k.v x", "GIT config --global k.v x",
                # 5s round 2 H8: config reached through an alias, git env config, a substitution, xargs
                "git config alias.x config && git x --global k.v y", "git x --global core.hooksPath y",
                "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.y GIT_CONFIG_VALUE_0=config git y --global k.v x",
                "git --config-env=alias.y=X y --global k.v x", "git `echo config` --global k.v x",
                "git $(echo config) --global k.v x", "echo config --global k.v x | xargs -I{} git {}",
                "git c --gl k.v x", "git c --sys k.v x"):
        c, e = bash(cmd)
        check(f"21. git config write denied: {cmd}", c == 2 and GITCONFIG in e, f"code={c} err={e[:100]}")
    for cmd in ("git config --global --get user.name", "git config --global -l", "git config --global --list",
                "git config --system --get-regexp x", "git config --global --show-origin --get user.name",
                "git config --global --show-scope --get user.name", "git config get --global user.name",
                "git config list --global", "git config --file ~/x.cfg --get k.v",
                "cat ~/.gitconfig", "grep name ~/.config/git/config", "git config --get user.name",
                "git config k.v x", "git status", "git log --oneline", "git log --grep config",
                "git checkout -- config/routes.rb", "git add config/x.yml", "echo git config --global k",
                "grep 'git config --global' README.md", "grep -- --global README.md && git status",
                "git config --global --get user.name && git log -1"):
        c, e = bash(cmd)
        check(f"21. allowed: {cmd}", c == 0 and not e, f"code={c} err={e[:100]}")
    # 5s round 3 H8a: an alias set in a repo (or by GIT_CONFIG_*) that carries `config` itself
    repo = os.path.join(td, "repo-gc"); os.makedirs(repo)
    genv = {**os.environ, "HOME": home, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q", repo], check=True, env=genv)
    for k, v in (("alias.w", "config --global"), ("alias.v", "!git config --global k.v x"),
                 ("alias.st", "status"), ("alias.lg", "log --oneline")):
        subprocess.run(["git", "-C", repo, "config", k, v], check=True, env=genv)
    # 5s round 4 H8b-d: any subcommand that is not a real git command is opaque (an alias defined in
    # the same command, read from another repo, an include, --config-env, GIT_CONFIG blinding a lookup)
    for cmd in (f"git -C {repo} w core.hooksPath x", f"git -C {repo} v", "git w core.hooksPath x",
                "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.y GIT_CONFIG_VALUE_0='config --global' git y k.v x",
                "git -c 'alias.z=!sh -c x' z", f"git -C {repo} st", "git lg -3", "git nosuchalias",
                "git config alias.t 'config --gl''obal' && git t core.hooksPath /tmp/h",
                f"git --git-dir={repo}/.git w k.v x", f"GIT_DIR={repo}/.git git w k.v x",
                "git -c include.path=/tmp/x w k.v x", "V=x git --config-env=alias.w=V w k.v x",
                "GIT_CONFIG=/dev/null git v",
                # 5s round 5 H8e (owner: builtins only): a main/others name can fall back to an alias
                "git --exec-path=/x mergetool", "GIT_EXEC_PATH=/x git mergetool", "git submodule status",
                # 5s round 6 H8f: a wrapper flag's value taken for the head
                "env -u FOO git zzal", "env -C . git zzal", "env -S 'git zzal'", "nice -n 5 git zzal",
                "exec -a foo git zzal", "timeout 5 git -C /tmp zzal",
                # 5s round 7 H9a/H9b: an option value taken for the subcommand; no visible subcommand
                "env -u FOO git -c x.y=status zzal", "nice -n 5 git -c x.y=status zzal",
                "env -u FOO git --config-env=x.y=status zzal", "echo zzal | xargs git",
                "timeout 5 git --version",
                # 5s round 8 H10a/H10b: xargs splicing words into git's arguments; a glob for git
                "echo x.y=1 zzal | xargs -J % git -c % status", "echo a | xargs -I % git -C % status",
                "/usr/bin/gi? zzal", "gi[t] zzal", "echo zzal | xargs /usr/bin/gi?",
                "timeout 5 /usr/bin/g?t zzal", "gi? config --global k.v x",
                # 5s round 9 H11h (owner: fix in PR 5): man's pager option and brew run commands
                "man -P 'git config --global k.v x' ls", "man --pager='git config --global k.v x' ls",
                "man -H'git zzal' ls", "brew ruby -e 'system(\"git config --global k.v x\")'",
                # 5s round 10: bracket globs, a pager from the env, a pager string git cannot be found in
                "/usr/bin/[g][i][t] config --global k.v x", "[g]i? zzal", "g[i]? zzal",
                "MANPAGER='git config --global k.v x' man ls", "PAGER='git zzal' man ls",
                "man -P 'g\"\"it config --global k.v x' ls"):
        c, e = run({**payload("Bash", command=cmd), "cwd": repo}, home)
        check(f"21. alias reaching config denied: {cmd.replace(td, '<td>')}", c == 2 and GITCONFIG in e,
              f"code={c} err={e[:100]}")
    for cmd in ("git status", "git log -3", "git -C /tmp rev-parse --show-toplevel", "git worktree list",
                "git --version", "git", "nice -n 5 git status", "env -u FOO git log -1",
                "timeout 5 git -C /tmp status", "cd git", "nice -n 5 git -c x.y=z status",
                "man git", "man git-config", "rm -f *.tmp-none", "ls ???", "cp * /tmp/none-dir"):
        c, e = run({**payload("Bash", command=cmd), "cwd": repo}, home)
        check(f"21. alias allowed: {cmd.replace(td, '<td>')}", c == 0 and not e, f"code={c} err={e[:100]}")
    for label, path in (("a repo-local .gitconfig", os.path.join(work, ".gitconfig")),
                        ("a repo .git/config", os.path.join(work, ".git", "config")),
                        ("~/.config/git/ignore", os.path.join(home, ".config", "git", "ignore"))):
        c, e = run(payload("Write", file_path=path), home)
        check(f"21. Write allowed: {label}", c == 0 and not e, f"code={c} err={e[:100]}")


def settings_cases():
    with open(os.path.join(ROOT, "claude", "settings.json")) as f:
        raw = f.read()
    s = json.loads(raw)
    # 7. the security context names the config repo's checkout, not a hard-coded path
    check("7. settings.json security context says 'this config repo's checkout'",
          "this config repo's checkout" in raw and "~/dotfiles" not in raw)

    # 16. the guard is registered on every tool it judges
    entries = [e for e in s["hooks"]["PreToolUse"]
               if any("gate-state-guard.py" in h["command"] for h in e["hooks"])]
    for tool in ("Edit", "Write", "NotebookEdit", "Bash"):
        check(f"16. a PreToolUse matcher registering the guard matches {tool}",
              any(re.fullmatch(e["matcher"], tool) for e in entries), str([e["matcher"] for e in entries]))
    cmds = [h["command"] for e in entries for h in e["hooks"] if "gate-state-guard.py" in h["command"]]
    check("16. its command points at the hook file",
          bool(cmds) and all(c == 'python3 "$HOME/.claude/hooks/gate-state-guard.py"' for c in cmds)
          and os.path.isfile(os.path.join(HERE, "gate-state-guard.py")), str(cmds))

    # AC 1: MCP calls reach both path guards through one PreToolUse entry
    for hook in ("gate-state-guard.py", "public-text-guard.py"):
        command = f'python3 "$HOME/.claude/hooks/{hook}"'
        mcp = [e for e in s["hooks"]["PreToolUse"]
               if any(h["command"] == command and h.get("timeout") == 10 for h in e["hooks"])
               and not any(re.fullmatch(e["matcher"], t) for t in ("Write", "Bash"))]
        check(f"1. {hook} is registered on an MCP-only PreToolUse matcher",
              len(mcp) == 1, str([e["matcher"] for e in mcp]))
        for name in ("mcp__chrome-devtools__take_screenshot", "mcp__any__tool"):
            check(f"1. the {hook} MCP matcher matches {name}",
                  any(re.fullmatch(e["matcher"], name) for e in mcp))
        check(f"1. the {hook} MCP matcher does not match Bash",
              not any(re.fullmatch(e["matcher"], "Bash") for e in mcp))


def main():
    settings_cases()
    with tempfile.TemporaryDirectory() as td:
        edit_cases(td)
        bash_cases(td)
        mcp_cases(td)
        settings_local_cases(td)
        settings_json_cases(td)
        hook_file_cases(td)
        import_guard_cases(td)
        mcp_exception_cases(td)
        pointer_cases(td)
        exception_cases(td)
        message_cases(td)
        nested_session_cases(td)
        plugins_cases(td)
        links_cases(td)
        transcripts_cases(td)
        raw_fallback_cases(td)
        gitconfig_cases(td)
    print()
    failed = [n for n, ok in results if not ok]
    print(f"{len(results)-len(failed)}/{len(results)} passed")
    if failed:
        print("FAILED: " + "; ".join(failed)); return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
