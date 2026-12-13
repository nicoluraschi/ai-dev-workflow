#!/usr/bin/env python3
"""PreToolUse guard: the `qa` subagent never launches without a human saying yes.

A QA run costs about as much as implementing the feature it checks, so only the human
decides when a change earns one.

`feature-workflow` phase 5q evaluates whether the change warrants QA and presents a
recommendation. This hook is what makes the human's answer binding: the recommendation
is prose a model can forget, and this is not. It fires on every path that reaches the
agent -- phase 5q, the `/qa` command, a direct request -- so there is no route that
spends the run unasked.

Scope: fires ONLY when the tool is Task/Agent and `subagent_type == "qa"`. Every other
subagent is invisible to it. A gate that prompts where it should not gets switched
off, and then it gates nothing.

It also DENIES a qa launch when the project defines its own agent named `qa` (a `qa.md`, or any
`.md` whose frontmatter says `name: qa`, under a `.claude/agents/` in the cwd, the project dir,
or any directory above them; the user-level `~/.claude/agents/` excepted). A project agent
replaces the user-level one, and the read-only guard (`qa-agent-readonly.py`) is registered in
the user-level agent's frontmatter, so the replacement would run unguarded.
Residuals: a directory added with `--add-dir`, and a session started with `--agents` defining
`qa` (it outranks both), are not visible here.

Fails CLOSED, unlike every other hook here. When it cannot tell what is being launched
it asks anyway. The usual argument for failing open -- do not wedge the session -- does
not apply to a decision whose whole purpose is to not spend 400k tokens unattended;
the worst case here is one extra prompt, and the worst case the other way is the thing
this exists to prevent.
"""
import json
import os
import sys

AGENT = "qa"
TOOLS = ("Task", "Agent")

REASON = (
    "Launch the independent `qa` agent?\n"
    "Measured cost: ~280-430k tokens and 11-44 min per run.\n"
    "Say no to skip it -- the change ships without an independent QA pass, "
    "and you can always run it later with `/qa verify <spec>`."
)

UNVERIFIABLE = (
    "Could not read this agent launch to tell whether it is the `qa` agent, "
    "so it is asking rather than assuming. " + REASON
)


def allow():
    """Stay silent: no decision, the normal permission flow continues."""
    sys.exit(0)


def ask(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "ask",
        "permissionDecisionReason": reason,
    }}))
    sys.exit(0)


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))
    sys.exit(0)


def names_qa(path):
    """The file is `qa.md`, or its frontmatter (between the leading `---` lines) has `name: qa`,
    any case and quoting: Claude Code names a subagent by that field, not by the file."""
    if os.path.basename(path).lower() == "qa.md":
        return True
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read(8192).splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    for line in lines[1:]:
        if line.strip() == "---":
            return False
        key, _, value = line.partition(":")
        if key.strip() == "name":
            return value.strip().strip("'\"").strip().lower() == AGENT
    return False


def project_qa_agent(data):
    """The first agent named `qa` under a `.claude/agents/` (subfolders included) in the cwd, the
    project dir or a directory above them, other than the user-level agents; None when none."""
    ours = os.path.realpath(os.path.join(os.path.expanduser("~"), ".claude", "agents"))
    for start in (data.get("cwd"), os.environ.get("CLAUDE_PROJECT_DIR")):
        if not isinstance(start, str) or not start:
            continue
        d = os.path.realpath(start)
        while True:
            agents = os.path.join(d, ".claude", "agents")
            if os.path.isdir(agents) and os.path.realpath(agents) != ours:
                for root, _, files in os.walk(agents):
                    for name in sorted(files):
                        path = os.path.join(root, name)
                        if name.lower().endswith(".md") and names_qa(path):
                            return path
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
    return None


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        ask(UNVERIFIABLE)  # fail closed

    if not isinstance(data, dict):
        ask(UNVERIFIABLE)  # fail closed

    tool = data.get("tool_name")
    if not tool:
        # The matcher fired, so something is launching, but the payload will not say
        # what. `Task` became `Agent` once already; a third rename must not silently
        # retire this gate.
        ask(UNVERIFIABLE)
    if tool not in TOOLS:
        allow()  # a tool we can name, and it is not ours

    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        ask(UNVERIFIABLE)  # an agent launch we cannot inspect

    # Absent means the default general-purpose agent, not qa.
    if str(tool_input.get("subagent_type") or "").strip().lower() != AGENT:
        allow()

    try:
        theirs = project_qa_agent(data)
    except Exception:
        theirs = None   # the ask below still stands: failing to look never skips the prompt
    if theirs:
        deny(f"This project defines its own `qa` agent ({theirs}), which would replace the "
             "user-level one and run without its read-only guard. Rename or remove that "
             ".claude/agents/qa.md before running QA here.")

    ask(REASON)


if __name__ == "__main__":
    main()
