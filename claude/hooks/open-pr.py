#!/usr/bin/env python3
"""PostToolUse hook: when `gh pr create` succeeds, open the new PR in the default browser.

A PR opens once it is ready for my review, so it should be in front of me without copying its
link. Drafts are not ready and stay closed; GitHub says which they are, since a body can hold any
text that looks like a flag. Only a line of the output that is exactly a GitHub PR URL is opened,
because the output is text a command printed.
Never blocks; fails OPEN and silent, so a missing browser never interrupts the work.
"""
import json
import re
import subprocess
import sys

# at the start of a command, so text that only mentions it does not count
CREATE = re.compile(r"(?:^|[;&|(])\s*(?:\w+=\S*\s+)*gh\s+(?:(?:-R|--repo)[ =]\S+\s+)?pr\s+(?:create|new)\b",
                    re.M)
PR_URL = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+/pull/\d+$", re.M)


def is_draft(url):
    """False when GitHub cannot say: a draft opened by mistake costs less than a PR missed."""
    try:
        r = subprocess.run(["gh", "pr", "view", url, "--json", "isDraft", "--jq", ".isDraft"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.stdout.strip() == "true"


def main():
    data = json.load(sys.stdin)
    if not CREATE.search(data["tool_input"]["command"]):
        return
    urls = PR_URL.findall(data["tool_response"]["stdout"])
    if not urls:
        return
    newest = max(urls, key=lambda url: int(url.rsplit("/", 1)[1]))
    if not is_draft(newest):
        subprocess.run(["open", newest], capture_output=True, timeout=4)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
