#!/usr/bin/env python3
"""UserPromptSubmit hook: put the project, and its colour, at the start of the session's name.

`claude agents` lists every session in one place, and its rows do not say which project each one
belongs to. This names them `<colour> <project> · <title>`, on the next prompt, so sessions that
were already open get it too. The colour is a line `<project> <emoji>` in
~/.config/ai-workflow/project-colors; a project without one gets a plain marker.

`session_title` in the payload is the name a person, `--name` or this hook set; a generated title
is not in it, so that one is read from the transcript. A name set here hides later generated ones,
so a prompt too short to name the work ("go") sets none and the next prompt decides.
Never blocks; fails OPEN on any error, leaving the name as it was.
"""
import json
import re
import sys
from pathlib import Path

COLOURS = ".config/ai-workflow/project-colors"
NO_COLOUR = "◽"
MAX_TITLE = 50
MIN_WORDS = 3


def project_for(cwd):
    """The repo's folder name: ~/worktrees/<repo>/... (even once that worktree is deleted), else
    the repo or linked worktree the folder is in, else the folder itself."""
    path = Path(cwd).resolve()
    worktrees = (Path.home() / "worktrees").resolve()
    if worktrees in path.parents:
        return path.relative_to(worktrees).parts[0]
    for folder in (path, *path.parents):
        git = folder / ".git"
        if git.is_dir():
            return folder.name
        if git.is_file():  # linked worktree: "gitdir: <repo>/.git/worktrees/<name>"
            gitdir = git.read_text().removeprefix("gitdir:").strip()
            return (folder / gitdir.split("/.git/")[0]).resolve().name
    return path.name


def read_colours():
    try:
        rows = [line.split() for line in (Path.home() / COLOURS).read_text().splitlines()]
    except OSError:
        rows = []
    return {r[0]: r[1] for r in rows if len(r) == 2}


def strip_prefix(title, project, colours):
    """Drop a prefix this hook wrote: any project behind a known marker, or a known project behind
    any emoji (its colour changed). A name a person typed keeps all its words."""
    markers = "|".join(re.escape(m) for m in (NO_COLOUR, *colours.values()))
    projects = "|".join(re.escape(p) for p in (project, *colours))
    return re.sub(rf"^(?:(?:{markers}) [^·]+|[^\w\s]+ (?:{projects})) · ", "", title)


def generated_title(transcript):
    """The last title Claude Code generated, or "" when there is none yet."""
    title = ""
    try:
        with open(transcript, "rb") as f:
            for line in f:
                if b'"ai-title"' in line:
                    record = json.loads(line)
                    if record.get("type") == "ai-title":
                        title = record.get("aiTitle") or title
    except (OSError, ValueError):
        pass
    return title


def title_from(prompt):
    """The prompt's first line of plain text, or "" when it cannot name the work: a slash command,
    markup such as a task notification, or fewer than MIN_WORDS words."""
    lines = (" ".join(line.split()) for line in prompt.splitlines())
    text = next((line for line in lines if line), "")
    if text.startswith(("/", "<")) or len(text.split()) < MIN_WORDS:
        return ""
    return text if len(text) <= MAX_TITLE else text[:MAX_TITLE - 1].rstrip() + "…"


def main():
    data = json.load(sys.stdin)
    project = project_for(data["cwd"])
    if not project:
        return
    colours = read_colours()
    prefix = f"{colours.get(project, NO_COLOUR)} {project} · "
    title = (data.get("session_title") or generated_title(data.get("transcript_path") or "")
             or title_from(data.get("prompt") or ""))
    if not title or title.startswith(prefix):
        return
    title = prefix + strip_prefix(title, project, colours)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                             "sessionTitle": title}}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
