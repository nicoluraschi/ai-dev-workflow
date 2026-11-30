#!/usr/bin/env python3
"""ConfigChange and Stop guard: settings files must not switch the hooks off or hide them.

Spec 2026-11-public-split-guard-gaps AC 14 and 15. One file, dispatching on `hook_event_name`.

ConfigChange (matcher `user_settings|project_settings|local_settings`; the payload carries `source`
and the absolute `file_path` of the changed file, not its new content, so the file is read). Exit 2
with a stderr reason blocks the change (probed: a blocked change does not apply, and the hook set
that was loaded before the change is the one that judges a change removing this hook):
  - project_settings, local_settings: blocked when the file is risky (`disableAllHooks`, `hooks`, any
    `env` key, any `enabledPlugins` entry; settings_sources.risky) or cannot be read;
  - user_settings: blocked when `hooks` (the whole hook objects, normalized JSON: a changed `timeout`
    or `async` counts), `env` or `enabledPlugins` differs from the config repo's `claude/settings.json`
    at HEAD (the repo this file lives in), or when the file or that reference cannot be read or parsed,
    or when it sets `disableAllHooks` to anything but false (any duplicate of the key counts). The
    other keys of the user file (permissions, model, ...) may change freely.
  Any error blocks. The reason names the class and the key names, never a path or a value. An
  unreadable payload, another `source` or another event is allowed.

Stop: a systemMessage naming each project or local settings file of the project dirs that is risky or
unreadable (relative path and key names, never a value); quiet when clean; "settings-guard: could not
check settings files" on an error. The user's own ~/.claude files are not project files.

The shared helper (settings_sources.py) is imported in a guard: when it cannot load, a change is
blocked ("a guard helper could not load") and Stop says it could not check. Stdlib only.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import settings_sources as ss  # noqa: E402
except Exception:   # a helper that cannot load (missing, unreadable, broken)
    ss = None

SOURCES = ("user_settings", "project_settings", "local_settings")
SHIPPED = "claude/settings.json"
ASK = "Ask the human to make this change themselves from the prompt with `!`."
COULD_NOT_CHECK = "settings-guard: could not check settings files"


def block(reason):
    print(f"settings-guard: blocked: {reason} {ASK}", file=sys.stderr)
    sys.exit(2)


GUARDED = ("hooks", "env", "enabledPlugins")


def guarded(settings):
    """{key: normalized JSON text, or None when absent} for the keys of a parsed settings object that
    change what runs (the whole hook objects, so a changed `timeout` or `async` counts); raises when
    it is no object. Other keys do not matter here."""
    if not isinstance(settings, dict):
        raise ValueError("settings are no object")
    return {k: json.dumps(settings[k], sort_keys=True) if k in settings else None for k in GUARDED}


def config_root():
    """The config repo this file lives in (<repo>/claude/hooks/settings-guard.py, <repo> a git work
    tree root), else None."""
    here = os.path.dirname(os.path.realpath(__file__))
    if os.path.basename(here) != "hooks" or os.path.basename(os.path.dirname(here)) != "claude":
        return None
    root = os.path.dirname(os.path.dirname(here))
    top = ss.git("-C", root, "rev-parse", "--show-toplevel")
    return root if top and os.path.realpath(top) == root else None


def shipped_guarded():
    root = config_root()
    text = ss.git("-C", root, "show", f"HEAD:{SHIPPED}") if root else None
    if text is None:
        raise ValueError("no shipped settings")
    return guarded(json.loads(text))


def judge(source, path):
    """The reason to block this change, or None."""
    text = ss.read_through(path)
    if source == "user_settings":
        if text is None or text is ss.UNREADABLE:
            return "the user settings file could not be read, so it cannot be checked."
        text = text.lstrip("﻿")
        pairs = json.loads(text, object_pairs_hook=list)   # every duplicate key, in order
        if any(k == "disableAllHooks" and v is not False for k, v in pairs):
            return "the user settings change sets disableAllHooks."
        now, shipped = guarded(json.loads(text)), shipped_guarded()
        changed = [k for k in GUARDED if now[k] != shipped[k]]
        if changed:
            return f"the user settings change alters {', '.join(changed)} from what the config repo ships."
        return None
    if text is None:
        return None
    if text is ss.UNREADABLE:
        return "the changed settings file could not be read."
    keys = ss.risky(text)
    if keys:
        return f"the {source.split('_')[0]} settings change holds {', '.join(keys)}."
    return None


def config_change(data):
    source, path = data.get("source"), data.get("file_path")
    if source not in SOURCES:
        sys.exit(0)
    if ss is None:
        block("a guard helper could not load, so this change cannot be checked.")
    try:
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ValueError("no file_path")
        reason = judge(source, path)
    except Exception:
        block("the settings change could not be judged.")
    if reason:
        block(reason)


def stop_findings(data):
    """['relative/path (keys)', ...] for each risky or unreadable project or local settings file."""
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and os.path.isabs(data.get("cwd")) else os.getcwd()
    home = ss.home()
    out = []
    for path in ss.settings_files([d for d in ss.project_dirs_or_raise(data) if d != home]):
        text = ss.read_through(path)
        if text is None:
            continue
        label = os.path.relpath(path, cwd)
        if text is ss.UNREADABLE:
            out.append(f"{label} (unreadable)")
        elif ss.risky(text):
            out.append(f"{label} ({', '.join(ss.risky(text))})")
    return out


def stop_message(data):
    """The systemMessage for Stop: "" when clean."""
    try:
        found = stop_findings(data)
    except Exception:
        return COULD_NOT_CHECK
    return "settings-guard: risky or unreadable settings files: " + "; ".join(found) if found else ""


def main():
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            sys.exit(0)
    except SystemExit:
        raise
    except Exception:
        sys.exit(0)
    event = data.get("hook_event_name")
    if event == "ConfigChange":
        config_change(data)
    elif event == "Stop":
        message = stop_message(data) if ss is not None else COULD_NOT_CHECK
        if message:
            print(json.dumps({"systemMessage": message}))
    sys.exit(0)


if __name__ == "__main__":
    main()
