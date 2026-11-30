"""Shared by the guards (gate-state-guard.py, settings-guard.py) and the gates (launch_env): the
helpers that read Claude Code settings files without trusting anything around them.

  home()            the OS home (the passwd entry), not $HOME: a settings `env` can set $HOME
  git(*args)        /usr/bin/git (else the first git found at import) with a scrubbed environment
  read_settings(p)  a settings file's text, None when absent, UNREADABLE when it is anything but a
                    small regular file (a link, FIFO, directory, a file over 256 KiB, no permission)
  read_through(p)   read_settings, but a symlink to a regular settings file is read at its target
  risky(x)          the risky top-level keys of settings (text or a parsed object): `disableAllHooks`,
                    `hooks`, any `env` key and any `enabledPlugins` entry (spec 2026-11-public-split-guard-gaps §4)
  GATE_ENV          the env vars the gate hooks read
  project_dirs(p)   the dirs whose settings files a payload `p` can run under
  settings_files(d) the settings.json and settings.local.json of each dir in `d`
  launch_env(v, p)  (value | None, reason): the env var `v` only when no settings file could have set it

Stdlib only. Helpers never raise: each public function catches internally and returns its
fail-closed value. Every importer wraps the import: a guard that cannot load this module denies.
"""
import json
import os
import pwd
import re
import shutil
import stat
import subprocess

MAX_SETTINGS = 256 * 1024
RISKY_KEYS = ("disableAllHooks", "hooks", "env", "enabledPlugins")
UNREADABLE = object()   # read_settings' answer for a file it will not read; `is` compares it
# The env vars the gate hooks read (spec §4): a settings file must never be what sets one.
GATE_ENV = ("CLAUDE_AUDIT_SKIP", "CLAUDE_MAIN_DIRTY_SKIP", "CLAUDE_RED_SUITE_SKIP",
            "CLAUDE_SESSION_HYGIENE_SKIP", "CLAUDE_AUDIT_STATE_DIR", "CLAUDE_AUDIT_RETRY_SECONDS")


def home():
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        return os.path.expanduser("~")


def _find_git():
    return "/usr/bin/git" if os.access("/usr/bin/git", os.X_OK) else shutil.which("git")


GIT = _find_git()   # fixed at import: a later PATH change cannot swap it


def git(*args):
    """stdout of `git *args` (stripped), or None on any failure. No PATH lookup, no GIT_* from the
    environment (GIT_DIR, GIT_WORK_TREE, GIT_CONFIG_* redirect the answer), HOME the OS home."""
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["HOME"] = home()
        r = subprocess.run([GIT, *args], capture_output=True, text=True, timeout=5, env=env)
    except Exception:
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def read_settings(path):
    """The text of the settings file at `path`; None when it does not exist; UNREADABLE otherwise
    unless it is a regular file of at most 256 KiB, opened without following a final symlink and
    without blocking on a FIFO. The BOM stays in the text (risky strips it)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except Exception:
        return UNREADABLE
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SETTINGS:
            return UNREADABLE
        data = os.read(fd, MAX_SETTINGS + 1)
        return UNREADABLE if len(data) > MAX_SETTINGS else data.decode("utf-8", "replace")
    except Exception:
        return UNREADABLE
    finally:
        os.close(fd)


class _Obj(list):
    """A JSON object as its [(key, value), ...] pairs: duplicate keys survive."""


def _names_in_text(text):
    """Risky keys a text names, quoted or bare, any case, with \\xNN and \\uXXXX escapes decoded: for
    settings no JSON parser accepts (comments, trailing commas, unquoted keys, depth), which Claude
    Code may still read. A bare word counts even in a comment: this only judges unparseable text."""
    decoded = re.sub(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4}))",
                     lambda m: chr(int(m.group(1) or m.group(2), 16)), text)
    return [k for k in RISKY_KEYS if re.search(r"(?<!\w)" + re.escape(k) + r"(?!\w)", decoded, re.I)]


def risky(obj_or_text):
    """The risky top-level keys of a settings object or text, [] when clean. `env` and `enabledPlugins` are risky
    unless an empty object. Text that does not parse is judged by the keys it names. Fails closed:
    an error answers with every risky key."""
    try:
        if isinstance(obj_or_text, dict):
            pairs = list(obj_or_text.items())
        elif isinstance(obj_or_text, str):
            text = obj_or_text.lstrip("﻿")
            try:
                data = json.loads(text, object_pairs_hook=_Obj)
            except (ValueError, RecursionError):
                return _names_in_text(text)
            if not isinstance(data, _Obj):
                return []
            pairs = list(data)
        else:
            return []
        found = set()
        for key, value in pairs:
            if key in ("disableAllHooks", "hooks"):
                found.add(key)
            elif key in ("env", "enabledPlugins") and not (isinstance(value, (dict, _Obj)) and not value):
                found.add(key)
        return [k for k in RISKY_KEYS if k in found]
    except Exception:
        return list(RISKY_KEYS)


TRANSCRIPT_SCAN = 64 * 1024 * 1024   # rows past this much of a transcript are not searched for a `cwd`


def _ancestors(d):
    out = [d]
    while os.path.dirname(out[-1]) != out[-1]:
        out.append(os.path.dirname(out[-1]))
    return out


def _first_cwd(transcript_path):
    """The first `cwd` (an absolute path) of a transcript, read whole row by whole row (a first row of
    any size is passed over), within its first TRANSCRIPT_SCAN bytes; else None."""
    if not isinstance(transcript_path, str) or not transcript_path:
        return None
    try:
        fd = os.open(transcript_path, os.O_RDONLY | os.O_NONBLOCK)
    except Exception:
        return None
    try:
        f = os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        return None
    try:
        with f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            seen = 0
            while True:
                raw = f.readline(TRANSCRIPT_SCAN - seen + 1)   # never more than the scan bound
                if not raw:
                    return None
                seen += len(raw)
                if seen > TRANSCRIPT_SCAN:
                    return None
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                cwd = row.get("cwd") if isinstance(row, dict) else None
                if isinstance(cwd, str) and os.path.isabs(cwd):
                    return cwd
    except Exception:
        return None
    return None


def _expand(starts):
    """Each start dir and its ancestors, its realpath's ancestors and its git top level's ancestors
    (git found by absolute path), then the OS home; no duplicates."""
    dirs = []
    for start in starts:
        start = os.path.normpath(start)
        top = git("-C", start, "rev-parse", "--show-toplevel")
        for d in (start, os.path.realpath(start), top):
            if d:
                dirs += _ancestors(d)
    dirs.append(home())
    return list(dict.fromkeys(dirs))


def project_dirs_or_raise(payload):
    """project_dirs, but an error propagates (launch_env turns one into "ignore the var")."""
    starts = []
    if isinstance(payload, dict):
        cwd = payload.get("cwd")
        if isinstance(cwd, str) and os.path.isabs(cwd):
            starts.append(cwd)
        first = _first_cwd(payload.get("transcript_path"))
        if first:
            starts.append(first)
    if not starts:
        starts.append(os.getcwd())
    launch_dir = os.environ.get("CLAUDE_PROJECT_DIR")   # a settings `env` cannot set it for a hook (probe 13)
    if launch_dir and os.path.isabs(launch_dir):
        starts.append(launch_dir)
    return _expand(starts)


def config_dir_files():
    """The user settings files of a launch CLAUDE_CONFIG_DIR (`<dir>/settings.json` and
    `settings.local.json`, with no `.claude` below it), else []."""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg and os.path.isabs(cfg):
        return [os.path.join(cfg, n) for n in ("settings.json", "settings.local.json")]
    return []


def project_dirs(payload):
    """The dirs whose settings files can apply to this call: the payload cwd and its ancestors, the
    transcript's first `cwd`, the launch CLAUDE_PROJECT_DIR, each one's git top level, and the OS
    home. Never raises."""
    try:
        return project_dirs_or_raise(payload)
    except Exception:
        return [home()]


def settings_files(dirs):
    """The `.claude/settings.json` and `.claude/settings.local.json` of each dir."""
    try:
        return [os.path.join(d, ".claude", n) for d in dirs for n in ("settings.json", "settings.local.json")]
    except Exception:
        return []


def read_through(path):
    """read_settings, except that a symlink to a regular settings file is read at its target (the
    user's ~/.claude/settings.json is one); a dangling or looping link stays UNREADABLE."""
    text = read_settings(path)
    if text is UNREADABLE and os.path.islink(path):
        real = os.path.realpath(path)
        return read_settings(real) if os.path.exists(real) else UNREADABLE
    return text


def _env_keys(text):
    """The names the `env` of a settings text sets, or None when the text cannot be judged (it does
    not parse, is no object, or has an `env` that is no object): then it may set any."""
    try:
        data = json.loads(text.lstrip("﻿"), object_pairs_hook=_Obj)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, _Obj):
        return None
    keys = set()
    for key, value in data:
        if key == "env":
            if not isinstance(value, _Obj):
                return None
            keys.update(k.split("=", 1)[0] for k, _ in value)   # `A=` reaches a hook as A="=..."
    return keys


def _sets(path, var):
    """True when the settings file at `path` sets `var`, or is a file that is there but cannot be
    judged (not a small regular file, unparseable): it counts as setting every var."""
    text = read_through(path)
    if text is None:
        return False
    if text is UNREADABLE:
        return True
    keys = _env_keys(text)
    return keys is None or var in keys


def launch_env(var, payload):
    """(value, reason): the env var `var` when it came from the launch environment, else (None, why).
    A settings `env` reaches a hook as an ordinary env var, so the var is trusted only when no
    settings file of the project dirs or the user could have set it; a file that cannot be judged
    counts as setting it. A var that is not set answers (None, ""). Fails closed."""
    try:
        value = os.environ.get(var)
        if value is None:
            return None, ""
        files = settings_files(project_dirs_or_raise(payload)) + config_dir_files()
        if not any(_sets(p, var) for p in files):
            return value, ""
    except Exception:
        pass
    return None, (f"{var} is set in a settings file, or a settings file could not be read, so it is "
                  f"ignored: only the launch environment can set it")
